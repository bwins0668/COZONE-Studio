"""Model check of the listing-completeness markers (v0.11 「完成就是下全了」): seeded random sequences of runs on a
fake newest-first profile, checked against an oracle after every step -- offline, real helpers, real files.

The world: one author folder and a fake profile (newest first) whose posts have 1-3 files; some files fail on their
first k download attempts (k = 1, 2 or forever), some posts fail to parse (``guard``); new posts appear at the top
between runs; the user deletes posts (files to a fake bin + ``trash.record_deleted``) and allows them again
(``trash.forget_deleted`` + ``common.mark_allowed``, what 「允许重新下载」 does); an anonymous listing may be capped at
K posts (抖音 / TikTok), TikTok may count posts it never lists (``short``).

A run drives the real helpers the way the engines do:
* ``ig`` -- ``InstagramEngine._profile`` itself (``make_streak``, ``DateGate``, ``guard``, ``listing_interrupted``,
  ``finish_listing(partial=…)``) with a fake client and queue;
* ``dy`` -- ``DouyinEngine._streak`` / ``_consume`` / ``_close_listing`` / ``_Listing`` in ``_profile``'s page loop
  (an anonymous listing ends at the login wall -> ``finish_listing(cap=…, quiet_cap=True)``);
* ``tt`` -- ``run_gallery_dl``'s marker logic, mirrored (``plan_scan(logged_in=…)``, the post streak, the 「最多 N
  条」 / date cuts, 「列出 N / 共 M」 -> ``cap`` / ``short``, ``keep_cap``; keep it in step with gdl_runner - the
  ``test_gallery_dl_*`` / ``test_tiktok_*`` tests below run the real one);
then the worker (``_listing_cut`` for an engine error, ``settle_listings``) -- or the scheduler: a run killed (取消 /
暂停 / watchdog / exit) while it lists or while its downloads finish gets ``mark_cut_short(options=…)`` when it saved
new files (``TaskState.cut_short``).  Downloads finish during the listing or after ``finish_listing`` (the pool); a
kill loses the rest.  Runs: subscription updates (「只补新内容」, the subscription's own 最多 N 条), manual runs (最多 N
条 / 日期范围 / 「只补新内容」 off), 重试 / 继续 of a killed run, logged in or not, interrupted listings, engine errors,
a library action while a run lists (允许 / 删除).

What the app owes (the oracle's own bookkeeping, not the marker's): every file a run set out to look at -- its
range (最多 N 条 / 日期范围) of the whole profile, all of it for a full scan, else as far as 「只补新内容」 goes on the
state the run started from (a work deleted while it listed counts as it saw it; a post that fails to parse has no
files, so it does not count; an anonymous run that hits the platform cap wanted the rest too) -- that is missing when
the run ends (failed, killed, interrupted, capped), and the files of an allowed work.  Posts no run ever set out to
fetch (older than the newest N a limited first run took) are not owed: 「只补新内容」 only adds new content.

A file / post may be given up once it failed ``GIVE_UP_ROUNDS`` download attempts (the oracle counts them itself).

v0.12: time passes (``Run.after`` hours before a run, ``("wait", hours)``; ``common.clock`` is the world's clock), and
a 抖音 profile may have a ``wall``: Douyin's risk control cuts every listing at the page that starts there (the engine
reports the depth: rounds, ``common._next_rounds``).  v0.13: an Instagram profile may have one too (a 429 on the grid
page that starts there); ``random_case(walls=True)`` generates them - the gate's default cases (tests/tools/
behaviour_diff.py) never do (``OG_MODEL_WALLS=1`` turns them on there; category ``g2-ig-wall``).  A TikTok wall (the
gallery-dl listing cut by a 429) is a ``KNOWN`` case: gallery-dl's runs report no depth.  v0.16: an Instagram wall may
be the server's refusal instead (``Config.wall_kind`` 'field': ``GraphQLServiceError``, HTTP 200 with field_exception);
it reports its depth like the 429 wall (category ``v016-ig-field-cut``: 6c76890 breaks TAIL there).

Invariants (``Violation.name``), checked after every step:
* G          a gap is never forgotten: every owed, missing file of a visible, not deleted post that the next unlimited
             incremental run (「只补新内容」 = S) would not reach is forced by the marker (for that login state), or
             (v0.12) lies under a recorded periodic re-check: a resting marker whose next forced full scan is due at
             most ``RECHECK_DAYS`` days after a full scan that really ran (so it is forced at least every 7 days)
* GLIM       a range recorded as scanned (``limited``; ``anon_limited`` for anonymous runs) holds no owed gap that a
             run limited to it would not reach
* DEL        deleted works never come back on profile runs
* ALLOW      an allowed work is back after the next run without limits that can see it (unless it failed again)
* I1         a clean, complete run without limits leaves no owed file of a visible post missing and a marker that does
             not force the next such run (``short``'s one more full scan apart)
* GIVEUP     a ``gaveup`` marker names only what failed ``GIVE_UP_ROUNDS`` times, and the run that wrote it says so
* GIVEUP_MSG the log gives up only what failed ``GIVE_UP_ROUNDS`` times
* NAMES      a marker names only files / posts that failed
* TAIL       (I3 / I6) the same kind of run repeated with nothing else happening settles: no forced full scan after a
             few runs (a forced scan of a range without a post apart, and v0.12 a periodic re-check that is due), a
             stable marker (v0.12: a tail that ends with that re-check gets one more run - the re-check may rewrite the
             marker once), and no owed file of its range (newest N / dates / everything) missing (v0.12: posts from
             the page the ``wall`` refuses on apart - no run can ever get them)
Not modelled: dry runs, several folders per task, posts the platform itself removes, pinned posts; new posts during a
tail (``test_new_works_between_updates_keep_a_resting_marker`` covers them for a wall).

``REGRESSIONS``: the shrunk violations of the v0.11 and v0.12 model-check rounds (each label starts with the invariant
it broke; ``guard-``: cases that guard a first fix or the oracle itself; v0.13: the Instagram walls, TAIL at v0.12.0).
``KNOWN``: open cases (strict xfail).
``OG_MODEL_RUNS=N`` sets the number of random sequences (default 100, a few seconds; walls included), ``OG_MODEL_SEED``
the first seed.  ``python -X utf8 tests/test_marker_model.py --runs 5000`` explores (walls included, ``--no-walls``)
and shrinks every violation to a minimal sequence (printed as a regression example).
"""
from __future__ import annotations

import io
import os
import random
import shutil
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, fields, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

if __name__ == "__main__":                      # exploration: a scratch %APPDATA%, never the real one
    _SCRATCH = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "Temp" / "og" / "model_mc"
    _SCRATCH.mkdir(parents=True, exist_ok=True)
    os.environ["APPDATA"] = str(_SCRATCH / "appdata")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import test_incremental_tiktok as TIT
from cozone.core import trash, worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines import douyin_engine as de
from cozone.engines import gdl_runner as gdl
from cozone.engines import ig_api
from cozone.engines import instagram_engine as ie
from cozone.engines.common import (GAVEUP, GIVE_UP_ROUNDS, SHORT, DateGate, IncompleteMarker, finish_listing,
                                     full_scan_note, limit_text, plan_scan, run_range)

FOREVER = 10 ** 6
BASE_DAY = date(2026, 6, 1)
PLATFORM = {"ig": "instagram", "dy": "douyin", "tt": "tiktok"}
TAIL_RUNS = 7               # runs of a quiescent tail
SETTLED_AFTER = 4           # ... none of them forced from this one on
TAIL_HOURS = 8.0            # v0.12: hours between two runs of a tail (more than common.ROUND_GAP)
START_TIME = 1_800_000_000  # v0.12: the world's clock at the start (unix seconds)


# ====================================================================== the case: a config and a list of actions
@dataclass(frozen=True)
class Config:
    style: str = "ig"                   # ig | dy | tt (see the module doc)
    S: int = 2                          # 「只补新内容」: settings.stop_on_existing
    cap: Optional[int] = None           # an anonymous listing shows the newest K posts only (dy / tt)
    hidden: int = 0                     # tt: posts the profile counts but never lists
    sub_max: Optional[int] = None       # the subscription's own 最多 N 条
    login: bool = True                  # the user's usual login state
    initial: tuple = ()                 # posts at the start, newest first: (day gap, (fails per file,), guard fails)
    wall: Optional[int] = None          # v0.12 dy (v0.13 ig, tt): every listing is cut at the page starting from here
    wall_kind: str = "429"              # v0.16 ig: '429' (a rate limit) or 'field' (the server's field_exception)


@dataclass(frozen=True)
class Run:
    stop: int = 2                       # stop_on_existing (0 = 「只补新内容」 off)
    max_items: Optional[int] = None
    dfrom: Optional[int] = None         # day index (``day_of``)
    dto: Optional[int] = None
    login: bool = True
    kill: Optional[tuple] = None        # ("list", k): before listing position k; ("wait", j): after j pool downloads
    interrupt: Optional[int] = None     # the listing fails before position k
    crash: Optional[int] = None         # an engine error escapes before position k
    outside: Optional[tuple] = None     # (k, "allow" | "del", i): a library action while the run lists
    seed: int = 0
    after: float = 0.0                  # v0.12: hours since the previous step


# actions: ("new", ((gap, fails, gfail), ...)) | ("del", i) | ("allow", i) | ("run", Run) | ("retry", seed)
#          | ("tail", Run) | ("wait", hours)


def _short(obj) -> str:
    """repr without default fields (regression examples stay readable)."""
    if isinstance(obj, (Config, Run)):
        d = type(obj)()
        args = [f"{f.name}={_short(getattr(obj, f.name))}" for f in fields(obj)
                if getattr(obj, f.name) != getattr(d, f.name)]
        return f"{type(obj).__name__}({', '.join(args)})"
    if isinstance(obj, tuple):
        inner = ", ".join(_short(x) for x in obj)
        return f"({inner},)" if len(obj) == 1 else f"({inner})"
    if isinstance(obj, list):
        return "[" + ", ".join(_short(x) for x in obj) + "]"
    if obj == FOREVER:
        return "FOREVER"
    return repr(obj)


def show_case(cfg: Config, actions: list) -> str:
    return f"({_short(cfg)},\n [" + ",\n  ".join(_short(a) for a in actions) + "])"


class Violation(AssertionError):
    def __init__(self, name: str, detail: str):
        super().__init__(f"{name}: {detail}")
        self.name, self.detail = name, detail
        self.step = -1


class _Kill(BaseException):
    """The scheduler killed the worker process: nothing of the run executes any more."""


class _Interrupt(Exception):
    pass


class _Crash(Exception):
    pass


# ====================================================================== the world
def day_of(d: int) -> str:
    return (BASE_DAY + timedelta(days=d)).strftime("%Y%m%d")


def ts_of(d: int) -> int:
    day = BASE_DAY + timedelta(days=d)
    return int(datetime(day.year, day.month, day.day, 12, tzinfo=common.TZ).timestamp())


@dataclass
class Post:
    pid: str
    d: int
    files: tuple


class World:
    def __init__(self, root: Path, cfg: Config):
        self.cfg, self.root = cfg, root
        self.platform = PLATFORM[cfg.style]
        self.folder = root / self.platform / "author"
        self.folder.mkdir(parents=True)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.cookies = root / "cookies.txt"             # a cookies file that exists = "logged in" (has_user_cookies)
        self.cookies.write_text("# model\n", "utf-8")
        self.posts: list[Post] = []                     # newest first
        self.fail_left: dict[str, int] = {}             # file name / post id -> failing attempts left
        self.fails: Counter = Counter()                 # failed attempts so far
        self.deleted: set[str] = set()                  # post ids in the bin
        self.allowed: set[str] = set()                  # allowed again, not checked back yet
        self.owed: set[str] = set()                     # file names the app owes (see the module doc)
        self.given_up: set[str] = set()                 # names a marker gave up
        self.retry: Optional[Run] = None                # 重试 / 继续 of the last killed run
        self.n = 0
        self.binned = 0
        self.now = float(START_TIME)                    # v0.12: the clock (common.clock reads it, see execute)
        self.full_times: set[int] = set()               # v0.12: when runs that scanned their range fully started
        d = 0
        for i, (gap, fails, gfail) in enumerate(cfg.initial):
            d = d - gap if i else 0
            self.posts.append(self._post(d, fails, gfail))

    def _post(self, d: int, fails: tuple, gfail: int) -> Post:
        pid = f"p{self.n:03d}"
        self.n += 1
        names = tuple(f"{day_of(d)}_{pid}_{i}.jpg" for i in range(1, len(fails) + 1))
        for name, k in zip(names, fails, strict=True):
            self.fail_left[name] = k
        self.fail_left[pid] = gfail if self.cfg.style != "tt" else 0
        return Post(pid, d, names)

    def add_new(self, specs) -> None:
        d = self.posts[0].d if self.posts else 0
        for gap, fails, gfail in specs:
            d += gap
            self.posts.insert(0, self._post(d, fails, gfail))

    def post(self, pid: str) -> Post:
        return next(p for p in self.posts if p.pid == pid)

    def visible(self, logged_in: bool) -> list:
        cap = self.cfg.cap
        return list(self.posts) if logged_in or cap is None else self.posts[:cap]

    def exists(self, name: str) -> bool:
        p = self.folder / name
        return p.exists() and p.stat().st_size > 0

    def done(self, name: str) -> bool:
        """On disk, or recorded as deleted (``file_exists``)."""
        return base.file_exists(self.folder / name)

    def gave_up(self, name: str) -> bool:
        """``name`` failed often enough that the app may stop forcing full scans for it."""
        return self.fails[name] >= GIVE_UP_ROUNDS

    def lost(self, p: Post) -> list:
        """The missing files of ``p`` the app still owes (not deleted, not failed often enough to give up)."""
        if p.pid in self.deleted or self.gave_up(p.pid):
            return []
        return [f for f in p.files if f in self.owed and not self.gave_up(f) and not self.exists(f)]

    def complete(self) -> dict:
        """post id -> every file of it on disk or deleted (what the incremental stop counts)."""
        return {p.pid: all(self.done(f) for f in p.files) for p in self.posts}

    def walk(self, posts: list, stop: int = 0, done: Optional[dict] = None, neutral=None) -> set:
        """The posts an incremental run (「只补新内容」 = ``stop`` or S) looks at, newest first (``done``: ``complete``
        as it was, default now; ``neutral``: posts that fail to parse in that run - no files, so they do not count;
        default: those that fail on their next attempt)."""
        if neutral is None:
            neutral = {p.pid for p in posts if self.fail_left.get(p.pid, 0) > 0}
        reach, n = set(), 0
        for p in posts:
            reach.add(p.pid)
            if p.pid in neutral:
                continue
            if done[p.pid] if done is not None else all(self.done(f) for f in p.files):
                n += 1
                if n >= (stop or self.cfg.S):
                    break
            else:
                n = 0
        return reach

    def intended(self, run: Run, forced: bool, done: Optional[dict] = None, neutral=None) -> list:
        """The posts a run sets out to look at, on the whole profile (also past an anonymous cap)."""
        o = options_of(run)
        posts = [p for p in self.posts if base.date_check(day_of(p.d), o) == 0]
        posts = posts[:run.max_items] if run.max_items else posts
        if forced or not run.stop:
            return posts
        reach = self.walk(posts, run.stop, done, neutral)
        return [p for p in posts if p.pid in reach]

    def owe(self, posts) -> None:
        self.owed.update(f for p in posts if p.pid not in self.deleted for f in p.files if not self.exists(f))

    # ------------------------------------------------------------ library actions
    def delete(self, i: int) -> Optional[str]:
        """「删除到回收站」 of one post (its files on disk go to the bin, their names to .og_deleted.txt)."""
        cands = [p for p in self.posts if p.pid not in self.deleted and any(self.exists(f) for f in p.files)]
        if not cands:
            return None
        p = cands[i % len(cands)]
        gone = []
        for f in p.files:
            src = self.folder / f
            if self.exists(f):
                self.binned += 1
                os.replace(src, self.bin / f"{self.binned}_{f}")
                gone.append(str(src))
        trash.record_deleted(sorted(gone))
        self.deleted.add(p.pid)
        self.allowed.discard(p.pid)
        base._deleted_cache.clear()
        return p.pid

    def allow(self, i: int) -> Optional[str]:
        """「允许重新下载」 of one deleted work (library_dialog.allow): off the record, then ``mark_allowed``."""
        rows = trash.deleted_records([str(self.folder)])
        if not rows:
            return None
        rec = rows[i % len(rows)]
        pid = None
        if trash.forget_deleted(rec["folder"], names=rec["names"], keys=[rec["key"]]):
            common.mark_allowed(rec["folder"])
            pid = next((p.pid for p in self.posts if f"{day_of(p.d)}_{p.pid}" == rec["key"]), None)
            if pid is not None:
                self.deleted.discard(pid)
                self.owe([self.post(pid)])
        base._deleted_cache.clear()
        return pid


# ====================================================================== one run (one worker process)
class Ctx:
    def __init__(self, world: World, run: Run, spec: TaskSpec, em: Emitter):
        self.world, self.run, self.spec, self.em = world, run, spec, em
        self.rnd = random.Random(run.seed)
        self.pending: list[Path] = []
        self.killed = False
        self.error: Optional[BaseException] = None
        self.fired: set[str] = set()
        self.looked: list[str] = []
        self.failed_now: set[str] = set()
        self.allowed_now: set[str] = set()
        self.index: dict[str, int] = {}
        self.forced = False
        self.recheck = False                    # v0.12: forced by a resting marker's periodic re-check that was due
        self.resting = False                    # v0.12: left incremental by a resting marker (its gap waits)
        self.done0: dict = {}                   # ``World.complete`` as the run started (+ deletions it saw)
        self.intended: list = []
        self.text = ""

    def at(self, k: int, page: bool = True) -> None:
        """Hook before listing position ``k`` (``page``: a listing request may fail here)."""
        r = self.run
        if r.outside and "outside" not in self.fired and k >= r.outside[0]:
            self.fired.add("outside")
            self.outside(r.outside[1], r.outside[2], k)
        if r.kill and r.kill[0] == "list" and "kill" not in self.fired and k >= r.kill[1]:
            self.kill(partial=True)
        if not page:
            return
        if r.crash is not None and "crash" not in self.fired and k >= r.crash:
            self.fired.add("crash")
            raise _Crash()
        if r.interrupt is not None and "interrupt" not in self.fired and k >= r.interrupt:
            self.fired.add("interrupt")
            raise _Interrupt()

    def outside(self, what: str, i: int, k: int) -> None:
        w = self.world
        if what == "allow":
            pid = w.allow(i)
            if pid is not None:
                self.allowed_now.add(pid)
        else:
            pid = w.delete(i)
            vis = [p.pid for p in w.visible(self.run.login)]
            if pid is not None and (pid not in vis or vis.index(pid) >= k):
                self.done0[pid] = True          # the run sees it deleted: its incremental stop counts it
        # (written by the GUI at a human pace: never within the mtime tick of the marker the run read)
        p = IncompleteMarker(w.folder).path
        try:
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 7_000_000_000))
        except OSError:
            pass

    def kill(self, partial: bool) -> None:
        self.fired.add("kill")
        if partial:                              # the pool was busy: some downloads finished before the end
            for path in self.pending:
                if self.rnd.random() < 0.5:
                    self.job(path)
        self.pending = []
        self.killed = True
        raise _Kill()

    def wait(self) -> None:
        """``dl.wait()``: the pool finishes its downloads (a ("wait", j) kill comes after j of them)."""
        r = self.run
        j = 0
        while True:
            if r.kill and r.kill[0] == "wait" and "kill" not in self.fired and (j >= r.kill[1] or not self.pending):
                self.kill(partial=False)
            if not self.pending:
                return
            self.job(self.pending.pop(0))
            j += 1

    def job(self, path: Path) -> None:
        """``MediaDownloader._download``: one ok / skip / fail event."""
        em, w = self.em, self.world
        if base.file_exists(path):
            em.file("skip", str(path), "已存在")
            return
        name = path.name
        if w.fail_left.get(name, 0) > 0:
            w.fail_left[name] -= 1
            w.fails[name] += 1
            self.failed_now.add(name)
            em.file("fail", str(path), "HTTP 500（模型）")
        else:
            path.write_bytes(b"x")
            em.file("ok", str(path))

    def queue(self, pid: str, folder: Path) -> tuple[int, int]:
        """One post's files -> (files, files that existed); the pool starts some downloads at once."""
        w = self.world
        post = w.post(pid)
        self.looked.append(pid)
        if w.fail_left.get(pid, 0) > 0:
            w.fail_left[pid] -= 1
            w.fails[pid] += 1
            self.failed_now.add(pid)
            raise ValueError("模型：作品数据异常")
        n_files = n_existing = 0
        for name in post.files:
            path = folder / name
            self.em.add_total(1)
            existed = base.file_exists(path)
            n_files += 1
            n_existing += int(existed)
            if self.rnd.random() < 0.5:
                self.job(path)
            else:
                self.pending.append(path)
        return n_files, n_existing


# ------------------------------------------------------------ ig: InstagramEngine._profile itself
class _IgClient:
    def __init__(self, ctx: Ctx, visible: list):
        self.ctx, self.visible = ctx, visible

    def user_info(self, username):
        return {"username": username, "id": "1", "is_private": False}

    def timeline(self, uid, url):
        wall = self.ctx.world.cfg.wall
        for k, p in enumerate(self.visible + [None]):
            try:
                self.ctx.at(k)
            except _Interrupt:
                raise OSError("模型：连接被重置") from None
            except _Crash:
                raise LookupError("模型：意外的接口数据") from None
            if p is None:
                return
            if wall is not None and k >= refused_from(wall):
                # v0.13: Instagram refuses the grid page that starts here (429), as on every run
                self.ctx.fired.add("wall")
                if self.ctx.world.cfg.wall_kind == "field":
                    # v0.16: ... or answers it with the server's field_exception (HTTP 200, no data)
                    raise ig_api.GraphQLServiceError("Instagram 暂时无法返回帖子列表（field_exception，模型）")
                raise ie.RateLimited("HTTP 429（模型）")
            yield {"code": p.pid, "taken_at": ts_of(p.d)}


class _IgEngine(ie.InstagramEngine):
    def __init__(self, ctx: Ctx):
        self.ctx = ctx

    def _queue_post(self, media, folder):
        return self.ctx.queue(str(media["code"]), folder)


def run_ig(world: World, ctx: Ctx, spec: TaskSpec, em: Emitter) -> None:
    eng = _IgEngine(ctx)
    eng.spec, eng.em = spec, em
    eng.client = _IgClient(ctx, world.visible(ctx.run.login))
    eng.dl = ctx
    try:
        eng._profile("author", "")
    finally:                                     # InstagramEngine.run: finally dl.wait()
        if not ctx.killed:
            ctx.wait()


# ------------------------------------------------------------ dy: DouyinEngine's listing pieces in _profile's loop
def page_size(wall: int) -> int:
    """v0.12: the page size of a profile with a ``wall`` (``run_dy``)."""
    return (2, 3, 5)[wall % 3]


def refused_from(wall: int) -> int:
    """v0.12: the first listing position no run gets - the start of the first page at or past the ``wall``."""
    return -(-wall // page_size(wall)) * page_size(wall)


class _DyEngine(de.DouyinEngine):
    def __init__(self, ctx: Ctx):
        self.ctx = ctx

    def _queue(self, aw, folder):
        pid = str(aw["aweme_id"])
        self.ctx.at(self.ctx.index[pid], page=False)
        return self.ctx.queue(pid, folder)


def run_dy(world: World, ctx: Ctx, spec: TaskSpec, em: Emitter) -> None:
    o = spec.options
    eng = _DyEngine(ctx)
    eng.spec, eng.em, eng.logged_in = spec, em, ctx.run.login
    eng._gate = DateGate(o, em)
    folder = world.folder
    visible = world.visible(ctx.run.login)
    ctx.index = {p.pid: k for k, p in enumerate(visible)}
    total = len(world.posts)
    try:
        if not visible:
            em.log("该用户没有公开作品")             # (_profile returns: no marker decision)
            return
        capped_before = de._capped(folder)
        ls = de._Listing(o.max_items, eng._streak(folder, capped_before))
        eng.gate.announce()
        items = [{"aweme_id": p.pid, "create_time": ts_of(p.d), "is_top": 0} for p in visible]
        wall = world.cfg.wall
        # (the page size of a real profile does not change from run to run: with a wall it is the world's own)
        size = ctx.rnd.choice((2, 3, 5)) if wall is None else page_size(wall)
        exhausted = False
        try:
            for start in range(0, len(items), size):
                try:
                    ctx.at(start)
                except _Interrupt:
                    if ls.n_works == 0:
                        raise common.TransientError("模型：作品列表获取失败") from None
                    em.warn(f"作品列表获取中断（模型）：已下载的 {ls.n_works} 个作品保留，下次运行将完整扫描以补齐缺口")
                    ls.incomplete = "模型：作品列表获取中断"
                    break
                except _Crash:
                    raise common.NeedLogin("模型：登录已失效") from None
                if wall is not None and start >= wall:
                    # v0.12: Douyin's risk control refuses this page, as on every run (DouyinEngine._profile)
                    ctx.fired.add("wall")
                    if ls.n_works == 0:
                        raise common.RateLimitedError("模型：抖音接口被风控") from None
                    ls.cut = ls.depth
                    em.warn("作品列表获取中断（模型：风控）：已下载的作品保留，" + common.gap_tail(em, folder, ls.cut))
                    ls.incomplete = "模型：抖音接口被风控"
                    break
                eng._consume(items[start:start + size], folder, ls, "user")
                if ls.done:
                    break
            else:
                exhausted = True
            if exhausted and not ls.done and ls.n_listed < total and not ctx.run.login:
                ls.capped = True                 # the scrolled page ends at the login wall (_after_api)
        except common.NeedLogin as e:
            if ls.n_listed:
                finish_listing(em, folder, complete=False, reason=str(e))
            raise
        eng._close_listing(folder, ls, capped_before)
    finally:                                     # DouyinEngine.run: finally dl.wait()
        if not ctx.killed:
            ctx.wait()


# ------------------------------------------------------------ tt: run_gallery_dl's marker logic
def run_tt(world: World, ctx: Ctx, spec: TaskSpec, em: Emitter) -> None:
    o = spec.options
    folder = world.folder
    anonymous = not common.has_user_cookies(spec)
    plan = plan_scan(spec, em, folder, logged_in=not anonymous)
    if plan.forced:
        em.warn(full_scan_note(folder, limit_text(o), run_range(o)))
    visible = world.visible(not anonymous)
    m = int(o.max_items or 0)
    dated = bool(o.date_from or o.date_to)
    own_range = bool(m) and not dated            # tiktok-range: the item list itself stops at N
    listing = visible[:m] if own_range else visible
    cut_limit = cut_date = cut_stop = stopped = aborted = walled = False
    accepted = streak = 0
    listed_depth = common.ListedPostDepth()
    wall = world.cfg.wall
    for k, p in enumerate(listing + [None]):
        try:
            ctx.at(k)
        except (_Interrupt, _Crash):
            aborted = True
            break
        if p is None:
            break
        if wall is not None and k >= refused_from(wall):
            ctx.fired.add("wall")               # v0.13: the listing page that starts here is refused (429)
            walled = True
            break
        if m and accepted >= m:
            cut_limit = True
            break
        listed_depth.post(p.pid)
        dc = base.date_check(day_of(p.d), o)
        if dc:
            cut_date = True
            if dc == 1:
                continue
            cut_stop = True                      # abort() at an older post
            break
        accepted += 1
        n_files, n_existing = ctx.queue(p.pid, folder)
        for number in range(n_files):
            listed_depth.file(p.pid, number < n_existing)
        if plan.limit and n_files:
            streak = streak + 1 if n_existing >= n_files else 0
            if streak >= plan.limit:
                stopped = True
                break
    ctx.wait()                                   # gallery-dl: the native pool is waited for first
    depth = listed_depth.snapshot(em, folder)
    if walled:
        reason = "gallery-dl: 429 模型"
        if em.ok + em.skip == 0:
            common.finish_gdl_listing_cut(em, folder, reason, depth=depth, empty=True)
            raise common.RateLimitedError("模型：请求过于频繁（gallery-dl: 429）")
        common.finish_gdl_listing_cut(em, folder, reason, depth=depth, rate_limited=True)
        return
    if em.ok + em.skip + em.fail == 0 and not cut_date:
        if aborted:
            common.finish_gdl_listing_cut(em, folder, "列表中断：模型", depth=depth, empty=True)
            raise common.TransientError("模型：列表获取失败")
        return
    if aborted:
        common.finish_gdl_listing_cut(em, folder, "列表中断：模型", depth=depth,
            empty=em.ok + em.skip == 0, message="列表获取中断（模型）：已下载的文件保留，")
        return
    partial = cut_limit or cut_date
    if own_range and not partial:
        partial = not len(listing) < m
    total = len(world.posts) + world.cfg.hidden
    natural = not stopped and not cut_limit and not cut_stop and not (own_range and partial)
    decided = natural and bool(total)
    cap = short = ""
    if decided and common.check_count(em, len(listing), total, "个作品", "TikTok "):
        if anonymous:
            cap = gdl.TT_CAP_MSG.format(n=len(listing), m=total)
        else:
            short = gdl.TT_SHORT_MSG.format(n=len(listing), m=total)
        em.warn(cap or short)
    finish_listing(em, folder, complete=True, cap=cap, short=short, keep_cap=anonymous and not decided,
                   partial=partial)


STYLES = {"ig": run_ig, "dy": run_dy, "tt": run_tt}


def options_of(run: Run) -> TaskOptions:
    return TaskOptions(stop_on_existing=run.stop, max_items=run.max_items,
                       date_from=day_of(run.dfrom) if run.dfrom is not None else None,
                       date_to=day_of(run.dto) if run.dto is not None else None)


def do_run(world: World, run: Run) -> Ctx:
    """One task: the engine, then the worker -- or the scheduler after it killed the worker."""
    base._deleted_cache.clear()                  # every task is a new worker process
    world.now += int(round(run.after * 3600))
    o = options_of(run)
    spec = TaskSpec(url=f"https://example.invalid/{world.platform}/author", platform=world.platform, kind="profile",
                    out_dir=str(world.root), cookies={"file": str(world.cookies)} if run.login else None, options=o)
    em = Emitter(io.StringIO())
    ctx = Ctx(world, run, spec, em)
    st0 = IncompleteMarker(world.folder).read()
    ctx.forced = bool(run.stop) and IncompleteMarker(world.folder).forces_full_scan(run.login, run_range(o))
    ctx.recheck = ctx.forced and bool(st0.get("recheck")) and int(st0.get("stuck") or 0) >= common.STUCK_ROUNDS
    ctx.resting = bool(run.stop) and not ctx.forced and common._resting(st0, world.now)
    if ctx.forced or not run.stop:
        world.full_times.add(int(world.now))
    ctx.done0 = world.complete()
    try:
        STYLES[world.cfg.style](world, ctx, spec, em)
    except _Kill:
        pass
    except Exception as e:  # noqa: BLE001 - run_worker: the engine raised (after files were reported?)
        ctx.error = e
        worker._listing_cut(spec, em, f"{type(e).__name__}: {e}")
    if ctx.killed:
        if em.ok > 0:                            # Scheduler._mark_cut_short (TaskState.cut_short: ok > 0)
            common.mark_cut_short(world.folder, options=o)
        # 重试 / 继续 of that task: a full scan once when it had saved new files (TaskState.interrupted)
        world.retry = replace(run, stop=0 if em.ok > 0 else run.stop, kill=None, interrupt=None, crash=None,
                              outside=None, after=0.1)
    else:
        worker._settle(em)
    # what it set out to fetch and did not get is owed now -- unless the run left the disk as it was: killed before
    # it saved a file (``TaskState.cut_short``), or failed before it saved one (the task shows the failure)
    ctx.intended = world.intended(run, ctx.forced, ctx.done0, neutral=ctx.failed_now)
    if not (ctx.killed and em.ok == 0) and not (ctx.error is not None and em.ok == 0):
        world.owe(ctx.intended)
    ctx.text = em._stream.getvalue()
    if ON_RUN is not None:
        ON_RUN(world, run, ctx)
    return ctx


# ====================================================================== the oracle
def mstate(folder: Path):
    st = IncompleteMarker(folder).read()
    if not st:
        return None
    return (st["kind"], frozenset(st["failed"]), st["cap"], st["scope"], tuple(st["limited"]),
            tuple(st.get("anon_limited") or ()))


GIVE_UP_SAID = "不再为它们强制完整扫描："


def announced(text: str) -> list:
    """The names a run's log says it gives up on."""
    out = []
    for line in text.splitlines():
        msg = parse_line(line).get("msg") or ""
        if GIVE_UP_SAID in msg:
            tail = msg.split(GIVE_UP_SAID, 1)[1].split(" 等 ", 1)[0]
            out += [n for n in tail.split("、") if n]
    return out


def rechecked(w: World, st: dict) -> bool:
    """v0.12 G: ``st`` is a resting marker (``common._resting``) whose next forced full scan is due exactly
    ``RECHECK_DAYS`` days after a run that really scanned fully - the gap is forced at least every 7 days."""
    if not common._resting(st, w.now):
        return False
    return int(st["recheck"]) - common.RECHECK_DAYS * 86400 in w.full_times


def check(w: World, ctx: Optional[Ctx] = None) -> None:
    """The invariants that hold after every step."""
    m = IncompleteMarker(w.folder)
    st = m.read()
    for n in st.get("failed") or ():
        if w.fails.get(n, 0) <= 0:
            raise Violation("NAMES", f"the marker names {n!r}, which never failed")
    if st.get("kind") == GAVEUP:
        new = [n for n in st["failed"] if n not in w.given_up]
        for n in new:
            if not w.gave_up(n):
                raise Violation("GIVEUP", f"{n} given up after {w.fails[n]} failed attempt(s)")
            if ctx is not None and n not in ctx.text:
                raise Violation("GIVEUP", f"{n} given up without a word")
        w.given_up.update(new)
    for n in announced(ctx.text) if ctx is not None else ():
        if not w.gave_up(n):
            raise Violation("GIVEUP_MSG", f"the log gives up {n} after {w.fails[n]} failed attempt(s)")
    for p in w.posts:
        if p.pid in w.deleted and any(w.exists(f) for f in p.files):
            raise Violation("DEL", f"deleted post {p.pid} is back on disk")
    for logged_in in (True, False):
        vis = w.visible(logged_in)
        reach = w.walk(vis)
        gap = [f for p in vis if p.pid not in reach for f in w.lost(p)]
        if gap and not m.forces_full_scan(logged_in) and not rechecked(w, st):
            raise Violation("G", f"{'logged in' if logged_in else 'anonymous'}: the next update never fetches {gap} "
                                 f"(marker {st or None})")
    bare = dict(st, limited=[], anon_limited=[])
    for key, logins in (("limited", (True, False)), ("anon_limited", (False,))):
        for r, logged_in in ((r, x) for r in st.get(key) or () for x in logins):
            if not common._forces(bare, logged_in, r):
                continue
            n, f, t = r
            o = TaskOptions(date_from=f or None, date_to=t or None)
            posts = [p for p in w.visible(logged_in) if base.date_check(day_of(p.d), o) == 0]
            posts = posts[:n] if n else posts
            reach = w.walk(posts)
            gap = [x for p in posts if p.pid not in reach for x in w.lost(p)]
            if gap:
                raise Violation("GLIM", f"range {r} counts as scanned, a run inside it never fetches {gap} "
                                        f"(marker {st})")


def check_run(w: World, run: Run, ctx: Ctx) -> None:
    """After a run (what it promised; works allowed while it listed are checked from the next run on)."""
    try:
        if not ctx.killed and ctx.error is None:
            _check_done(w, run, ctx)
    finally:
        w.allowed |= ctx.allowed_now


def _check_done(w: World, run: Run, ctx: Ctx) -> None:
    unlimited = run.max_items is None and run.dfrom is None and run.dto is None
    listed = not ({"interrupt", "crash", "wall"} & ctx.fired)
    vis = w.visible(run.login)
    # (v0.12: a run a resting marker left incremental is no clean full check - G covers its gap)
    if unlimited and listed and "outside" not in ctx.fired and ctx.em.fail == 0 and not ctx.resting:
        missing = [f for p in vis for f in w.lost(p)]
        if missing:
            raise Violation("I1", f"a clean run without limits left {missing} missing")
        m = IncompleteMarker(w.folder)
        if m.forces_full_scan(run.login) and m.read().get("kind") != SHORT:
            raise Violation("I1", f"a clean run without limits leaves a marker that forces the next one: {m.read()}")
    if unlimited and listed and not ctx.resting:
        for p in vis:
            if p.pid in w.allowed:
                bad = [f for f in w.lost(p) if f not in ctx.failed_now and p.pid not in ctx.failed_now]
                if bad:
                    raise Violation("ALLOW", f"allowed post {p.pid} is not back: {bad}")
                if not w.lost(p):
                    w.allowed.discard(p.pid)


def do_tail(w: World, run: Run) -> None:
    """(I3 / I6) The same run, again and again, nothing else happening."""
    forced, states = [], []
    runs, i = TAIL_RUNS, 0
    while i < runs:
        ctx = do_run(w, replace(run, seed=run.seed + i, after=TAIL_HOURS))
        check(w, ctx)
        check_run(w, run, ctx)
        # (a forced scan of a range without a single post does nothing an incremental one would not; v0.12: nor is
        # the periodic re-check of a listing stuck at a wall a forced scan the tail could do without)
        forced.append(ctx.forced and not ctx.recheck and ctx.em.ok + ctx.em.skip + ctx.em.fail > 0)
        states.append(mstate(w.folder))
        if i == TAIL_RUNS - 1 and ctx.recheck:
            # (v0.12: the design never promised that a re-check keeps the marker - it is a full scan: cut again, it is
            # a counted round and writes the interrupted marker anew, without the ``limited`` ranges (they count since
            # the marker last changed); anonymous, it may end at the platform cap before the wall (``cap``) - only that
            # the marker settles between two re-checks: a tail that ends with one gets one more run, which must keep it)
            runs += 1
        i += 1
    late = [i for i, f in enumerate(forced) if f and i >= SETTLED_AFTER]
    if late:
        raise Violation("TAIL", f"forced full scans in tail runs {late} of {forced} (marker {states[-1]})")
    if states[-1] != states[-2]:
        raise Violation("TAIL", f"the marker keeps changing: {states[-2]} -> {states[-1]}")
    o = options_of(run)
    vis = w.visible(run.login)
    # no run gets them: every listing is refused from the first page at the wall on (the posts of the page before it,
    # past the wall itself, are listed by every run that gets that far)
    behind = {p.pid for p in vis[refused_from(w.cfg.wall):]} if w.cfg.wall is not None else set()
    if rechecked(w, IncompleteMarker(w.folder).read()):
        # a resting marker: what the incremental stop does not reach waits for the periodic re-check (G checks it)
        reach = w.walk(vis)
        behind |= {p.pid for p in vis if p.pid not in reach}
    posts = [p for p in vis if base.date_check(day_of(p.d), o) == 0]
    posts = posts[:run.max_items] if run.max_items else posts
    missing = [f for p in posts if p.pid not in behind for f in w.lost(p)]
    if missing:
        raise Violation("TAIL", f"the range of {run} never gets {missing} (marker {states[-1]})")


def apply(w: World, a: tuple) -> Optional[Ctx]:
    kind = a[0]
    if kind == "new":
        w.add_new(a[1])
    elif kind == "del":
        w.delete(a[1])
    elif kind == "allow":
        pid = w.allow(a[1])
        if pid is not None:
            w.allowed.add(pid)
    elif kind in ("run", "retry"):
        run = a[1] if kind == "run" else (replace(w.retry, seed=a[1]) if w.retry is not None else None)
        if run is None:
            return None
        if kind == "retry":
            w.retry = None
        ctx = do_run(w, run)
        check(w, ctx)
        check_run(w, run, ctx)
        return ctx
    elif kind == "tail":
        do_tail(w, a[1])
    elif kind == "wait":
        w.now += int(round(a[1] * 3600))
        check(w)
    return None


# tests/tools/behaviour_diff.py watches cases through these hooks (None = off; they only read): ON_RUN(world, run,
# ctx) at the end of every run, ON_STEP(world, action) after every step (also one that raised)
ON_RUN = None
ON_STEP = None


def execute(cfg: Config, actions: list, root: Path, rnd: Optional[random.Random] = None,
            steps: int = 0) -> tuple[Optional[Violation], list]:
    """Run a case (or generate one on the fly with ``rnd``) in a fresh folder under ``root``: (violation, actions)."""
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    base.set_ignore_deleted(False)
    base._deleted_cache.clear()
    w = World(root, cfg)
    actions = list(actions)
    i = 0
    real_clock = common.clock
    common.clock = lambda: w.now                 # v0.12: the round rules run on the world's clock
    try:
        check(w)
        while True:
            if rnd is not None and i == len(actions) and i < steps:
                actions.append(gen_action(rnd, w, last=i == steps - 1))
            if i >= len(actions):
                break
            try:
                apply(w, actions[i])
            finally:
                if ON_STEP is not None:
                    ON_STEP(w, actions[i])
            i += 1
    except Violation as v:
        v.step = i
        return v, actions[:i + 1]
    finally:
        common.clock = real_clock
        shutil.rmtree(root, ignore_errors=True)
    return None, actions


# ====================================================================== random cases
def _fails(rnd: random.Random) -> int:
    r = rnd.random()
    return 0 if r < 0.85 else 1 if r < 0.90 else 2 if r < 0.94 else FOREVER


def _post_spec(rnd: random.Random, style: str) -> tuple:
    gap = rnd.choice((0, 1, 1, 2))
    files = tuple(_fails(rnd) for _ in range(rnd.choice((1, 1, 2, 3))))
    gfail = 0 if style == "tt" or rnd.random() > 0.04 else rnd.choice((1, FOREVER))
    return gap, files, gfail


def gen_config(rnd: random.Random, walls: bool = False) -> Config:
    """``walls`` (v0.13): Instagram profiles may get a wall too (drawn after everything else: without it the
    configs are the ones v0.12 drew)."""
    style = rnd.choice(("ig", "dy", "tt"))
    cap, hidden = None, 0
    n0 = rnd.randint(0, 9)
    if style != "ig" and rnd.random() < 0.5:
        cap = rnd.randint(2, 5)
        if style == "tt":
            n0 = max(n0, cap + 3)               # TikTok: a cap the 「列出 N / 共 M」 check can tell (gap >= 3)
    if style == "tt" and rnd.random() < 0.25:
        hidden = rnd.randint(3, 4)
    wall = rnd.randint(1, 6) if style == "dy" and rnd.random() < 0.4 else None    # v0.12 rounds
    cfg = Config(style=style, S=rnd.choice((1, 2, 2, 3)), cap=cap, hidden=hidden,
                 sub_max=rnd.choice((None, None, None, 2, 3, 5)), login=rnd.random() < 0.6,
                 initial=tuple(_post_spec(rnd, style) for _ in range(n0)), wall=wall)
    if walls and style == "ig" and rnd.random() < 0.4:
        cfg = replace(cfg, wall=rnd.randint(1, 6))
        cfg = replace(cfg, wall_kind=rnd.choice(("429", "field")))     # (v0.16; drawn last)
    return cfg


def gen_run(rnd: random.Random, w: World, sub: Optional[bool] = None, mods: bool = True) -> Run:
    cfg = w.cfg
    sub = rnd.random() < 0.6 if sub is None else sub
    login = cfg.login if rnd.random() < 0.75 else not cfg.login
    days = [p.d for p in w.posts] or [0]
    if sub:
        stop, max_items, dfrom, dto = cfg.S, cfg.sub_max, None, None
    else:
        stop = cfg.S if rnd.random() < 0.6 else 0
        max_items = rnd.choice((None, None, None, 1, 2, 3, 5, 8))
        dfrom = dto = None
        r = rnd.random()
        if r < 0.4:
            a, b = sorted((rnd.choice(days) + rnd.choice((-1, 0, 0, 1)), rnd.choice(days) + rnd.choice((-1, 0, 1))))
            dfrom, dto = (a, b) if r < 0.15 else (a, None) if r < 0.3 else (None, b)
    n = len(w.visible(login))
    kill = interrupt = crash = outside = None
    if mods:
        if rnd.random() < 0.14:
            kill = ("list", rnd.randint(0, n + 1)) if rnd.random() < 0.6 else ("wait", rnd.randint(0, 3))
        if rnd.random() < 0.08:
            interrupt = rnd.randint(0, n + 1)
        if cfg.style != "tt" and rnd.random() < 0.04:
            crash = rnd.randint(0, n + 1)
        if rnd.random() < 0.05:
            outside = (rnd.randint(0, n), rnd.choice(("allow", "allow", "del")), rnd.randrange(1000))
    after = rnd.choice((0.0, 0.1, 0.5, 2.0, 7.0, 13.0, 25.0))       # v0.12: hours since the previous step
    return Run(stop=stop, max_items=max_items, dfrom=dfrom, dto=dto, login=login, kill=kill, interrupt=interrupt,
               crash=crash, outside=outside, seed=rnd.randrange(1 << 30), after=after)


def gen_action(rnd: random.Random, w: World, last: bool = False) -> tuple:
    if last and rnd.random() < 0.7:
        return "tail", gen_run(rnd, w, sub=rnd.random() < 0.7, mods=False)
    r = rnd.random()
    if r < 0.12:
        return "new", tuple(_post_spec(rnd, w.cfg.style) for _ in range(rnd.randint(1, 3)))
    if r < 0.20:
        return "del", rnd.randrange(1000)
    if r < 0.26:
        return "allow", rnd.randrange(1000)
    if r < 0.31 and w.retry is not None:
        return "retry", rnd.randrange(1 << 30)
    if r < 0.37:
        return "wait", rnd.choice((3.0, 7.0, 30.0, 80.0, 170.0, 200.0))     # v0.12: time passes
    return "run", gen_run(rnd, w)


def random_case(seed: int, root: Path, walls: Optional[bool] = None) -> tuple[Config, Optional[Violation], list]:
    """``walls``: Instagram walls too (``gen_config``); default ``OG_MODEL_WALLS=1`` - the behaviour-diff gate calls
    this with two arguments, its cases have no Instagram wall unless that is set."""
    if walls is None:
        walls = os.environ.get("OG_MODEL_WALLS", "") == "1"
    rnd = random.Random(seed)
    cfg = gen_config(rnd, walls)
    v, actions = execute(cfg, [], root, rnd=rnd, steps=rnd.randint(4, 18))
    return cfg, v, actions


# ====================================================================== shrinking
def _simpler_run(r: Run, cfg: Config):
    for k in ("kill", "interrupt", "crash", "outside"):
        if getattr(r, k) is not None:
            yield replace(r, **{k: None})
    if r.dfrom is not None or r.dto is not None:
        yield replace(r, dfrom=None, dto=None)
        if r.dfrom is not None:
            yield replace(r, dfrom=None)
        if r.dto is not None:
            yield replace(r, dto=None)
    if r.max_items is not None:
        yield replace(r, max_items=None)
    if r.stop != cfg.S:
        yield replace(r, stop=cfg.S)
    if r.login != cfg.login:
        yield replace(r, login=cfg.login)
    if r.seed:
        yield replace(r, seed=0)
    if r.after:
        yield replace(r, after=0.0)
    if r.kill and r.kill[1]:
        yield replace(r, kill=(r.kill[0], r.kill[1] - 1))
    for k in ("interrupt", "crash"):
        if getattr(r, k):
            yield replace(r, **{k: getattr(r, k) - 1})
    if r.outside and r.outside[0]:
        yield replace(r, outside=(r.outside[0] - 1,) + tuple(r.outside[1:]))


def _simpler_posts(specs: tuple):
    for i in range(len(specs)):
        yield specs[:i] + specs[i + 1:]
    for i, (gap, fails, gfail) in enumerate(specs):
        for s in ((0, fails, gfail), (gap, fails[:1], gfail), (gap, tuple(0 for _ in fails), gfail),
                  (gap, fails, 0), (gap, tuple(min(f, 2) for f in fails), gfail)):
            if s != specs[i]:
                yield specs[:i] + (s,) + specs[i + 1:]


def _simpler(a: tuple, cfg: Config):
    kind = a[0]
    if kind in ("run", "tail"):
        for r in _simpler_run(a[1], cfg):
            yield kind, r
        if kind == "tail":
            yield "run", a[1]
    elif kind == "new":
        for s in _simpler_posts(a[1]):
            if s:
                yield "new", s
    elif kind in ("del", "allow", "retry") and a[1]:
        yield kind, 0
    elif kind == "wait" and a[1] > 1:
        yield kind, float(int(a[1] / 2))


def valid(cfg: Config) -> bool:
    """TikTok tells its anonymous cap only by 「列出 N / 共 M」 (``listing_short``: 3 or more missing); a cap closer to
    the total looks like a few hidden posts, which is normal -- not a case the app could get right."""
    return not (cfg.style == "tt" and cfg.cap is not None and len(cfg.initial) < cfg.cap + 3)


def _simpler_cfg(cfg: Config):
    cands = [replace(cfg, initial=s) for s in _simpler_posts(cfg.initial)]
    if cfg.cap is not None:
        cands.append(replace(cfg, cap=None))
    if cfg.hidden:
        cands.append(replace(cfg, hidden=0))
    if cfg.sub_max is not None:
        cands.append(replace(cfg, sub_max=None))
    if cfg.S > 1:
        cands.append(replace(cfg, S=cfg.S - 1))
    if cfg.wall is not None:
        cands.append(replace(cfg, wall=None))
        if cfg.wall > 1:
            cands.append(replace(cfg, wall=cfg.wall - 1))
    yield from (c for c in cands if valid(c))


def shrink(cfg: Config, actions: list, name: str, root: Path, budget: float = 120.0) -> tuple[Config, list]:
    """A minimal case that still breaks invariant ``name``."""
    t_end = time.monotonic() + budget

    def fails(c, acts) -> bool:
        v, _ = execute(c, acts, root)
        return v is not None and v.name == name

    changed = True
    while changed and time.monotonic() < t_end:
        changed = False
        size = max(1, len(actions) // 2)
        while size >= 1:
            i = 0
            while i < len(actions):
                cand = actions[:i] + actions[i + size:]
                if fails(cfg, cand):
                    actions, changed = cand, True
                else:
                    i += size
            size //= 2
        for i in range(len(actions)):
            for b in _simpler(actions[i], cfg):
                cand = actions[:i] + [b] + actions[i + 1:]
                if fails(cfg, cand):
                    actions, changed = cand, True
                    break
        for c in _simpler_cfg(cfg):
            if fails(c, actions):
                cfg, changed = c, True
                break
    return cfg, actions


# ====================================================================== regression examples (shrunk violations)
F = FOREVER
P = (0, (0,), 0)                    # a post with one file that downloads at once
# (label, config, actions): each broke the invariant in its label before the v0.11 model-check round
REGRESSIONS: list = [
    # finish_listing decided while the allowed work was still downloading; the run was killed before settle_listings:
    # the ``allowed`` marker was cleared and the work never came back
    ("G-kill-before-settle-allowed", Config(S=1, initial=(P, P, P)),
     [("run", Run(stop=1)), ("del", 2), ("allow", 0), ("run", Run(stop=1, kill=("wait", 0), seed=1))]),
    # ... or a failed file's retry was still running: its range was recorded as scanned (``limited``)
    ("GLIM-kill-before-settle-range", Config(S=1, initial=(P, P, (0, (0, 2, 0), 0))),
     [("new", (P, (0, (0, 0), 0))), ("run", Run(stop=1)), ("run", Run(stop=1, max_items=5, kill=("wait", 0)))]),
    # ... or the give-up was decided on part of the failures (and announced) and stayed
    ("GIVEUP_MSG-kill-before-settle", Config(S=1, initial=((0, (2,), 0), (0, (1,), 0))),
     [("run", Run(stop=1)), ("new", ((0, (0, 0), 0),)), ("run", Run(stop=1, max_items=2, kill=("wait", 1)))]),
    ("GIVEUP_MSG-interim-dy", Config(style="dy", S=1, login=False),
     [("new", (P,)), ("new", ((0, (1,), 0), (0, (2,), 0))), ("run", Run(stop=1, login=False)),
      ("run", Run(stop=1, max_items=3, login=False, seed=369137315))]),
    # a limited run retried one failed file (failed again) but not the other: both were given up, the other after a
    # single failure, and no run without limits was forced for it any more
    ("GIVEUP-unretried-ig", Config(S=1, initial=((0, (2,), 0), P, (0, (0, 0, 1), 0))),
     [("run", Run(stop=1)), ("run", Run(stop=1, max_items=2))]),
    ("GIVEUP-unretried-tt", Config(style="tt", S=1, initial=((0, (2,), 0), P, (0, (2,), 0))),
     [("run", Run(stop=1)), ("run", Run(stop=1, max_items=2))]),
    ("GIVEUP-unretried-dy", Config(style="dy", S=1, initial=(P, (0, (2,), 0))),
     [("run", Run(stop=1)), ("new", ((0, (0, 2, 0), 0),)), ("run", Run(stop=1, max_items=2)),
      ("run", Run(stop=1, max_items=2))]),
    # a limited run that kept an interrupted marker named files it never retried as given up
    ("GIVEUP_MSG-kept-marker-ig", Config(S=1, initial=(P, P, (0, (0, 2), 0), P, P, (0, (0, 2, 0), 0), P, P)),
     [("run", Run(stop=1, interrupt=1, seed=1)), ("run", Run(stop=1, max_items=8)), ("run", Run(stop=1, max_items=5))]),
    ("GIVEUP_MSG-kept-marker-tt",
     Config(style="tt", S=1, initial=(P, P, (0, (0, 2), 0), P, P, (0, (0, 2, 0), 0), P, P)),
     [("run", Run(stop=1, interrupt=1)), ("run", Run(stop=1, max_items=8)), ("run", Run(stop=1, max_items=5))]),
    # a logged-in limited run gave up a failure on a folder with an anonymous cap: ``gaveup`` + ``cap`` without the
    # range -> every later logged-in limited run was a forced full scan
    ("TAIL-gaveup-cap-dy", Config(style="dy", S=1, cap=5, initial=((0, (0,), F), (2, (0,), 0), (1, (0,), 0),
                                                                   (1, (0,), 0), (1, (0,), 0), (1, (0,), 0),
                                                                   (2, (0,), 0))),
     [("run", Run(stop=1, login=False)), ("tail", Run(stop=1, dfrom=-7))]),
    ("TAIL-gaveup-cap-tt", Config(style="tt", S=1, cap=3, initial=(P,) * 6),
     [("new", (P, (0, (F,), 0))), ("run", Run(stop=1, login=False)), ("tail", Run(stop=1, max_items=8))]),
    # an anonymous run whose listing ended at the platform cap recorded its range as scanned: logged-in runs inside it
    # were no longer forced and never fetched the works past the cap
    ("GLIM-anon-range-cap", Config(style="dy", S=1, cap=2, login=False),
     [("new", ((1, (0,), 0), (1, (0,), 0))), ("new", ((2, (0,), 0), (1, (0,), 0))), ("run", Run(stop=1, login=False)),
      ("new", ((1, (0,), 0), (1, (0,), 0))), ("run", Run(stop=0, dto=6, login=False))]),
    ("GLIM-anon-range-failed", Config(style="dy", S=1, cap=3, initial=(P, (2, (0,), 0), P, (0, (1,), 0))),
     [("run", Run(stop=1)), ("run", Run(stop=1, dto=-1, login=False))]),
    ("GLIM-anon-range-tt", Config(style="tt", S=1, cap=2, initial=(P, P, P, (0, (2,), 0), P)),
     [("new", ((2, (0,), 0), (2, (0,), 0))), ("run", Run(stop=1)), ("run", Run(stop=1, dto=2, login=False))]),
    # ... while anonymous limited runs must still count such a range (``anon_limited``): a first fix that recorded
    # nothing for them made every anonymous limited run a forced full scan (TAIL; the first case is GLIM before)
    ("GLIM-anon-limited-cap", Config(style="dy", S=1, cap=2, login=False),
     [("new", ((2, (0,), 0),)), ("new", ((0, (0, 2), 0), (2, (0,), 0))), ("run", Run(stop=1, login=False)),
      ("new", ((2, (0,), 0),)), ("tail", Run(stop=1, dto=5, login=False))]),
    ("guard-TAIL-anon-dated-hidden-tt", Config(style="tt", S=1, hidden=4, login=False, initial=(P, (2, (0,), 0))),
     [("run", Run(stop=1, login=False, interrupt=1)), ("tail", Run(stop=1, dto=-1, login=False))]),
    # the cap found again by an anonymous run that saved new works kept what logged-in limited runs had scanned - but
    # the newest 5 now held a new work past the cap that no logged-in run had seen
    ("GLIM-cap-new-works-past-the-cap", Config(style="tt", S=1, cap=2, login=False, initial=(P,) * 5),
     [("run", Run(stop=1, login=False)), ("run", Run(stop=1, max_items=5)), ("new", (P, P, P)),
      ("run", Run(stop=1, login=False))]),
    # an anonymous run found the cap on a marker it kept (unresolved failures): the cap was lost
    ("G-kept-marker-loses-cap", Config(style="dy", S=1, cap=4, login=False, initial=(P,)),
     [("new", ((1, (0,), 0), (1, (0,), 0))), ("new", ((2, (0,), 0), (2, (0, 2, 0), 0))),
      ("run", Run(stop=1, max_items=3, login=False)), ("run", Run(stop=1, max_items=3, login=False)),
      ("run", Run(stop=0, dto=5, login=False))]),
    # a cut-short 最多 3 条 run's gap (scope = newest 3) was closed by the next 最多 3 条 run after a new work had
    # pushed the gap down to the 4th place
    ("G-cut-short-count-scope", Config(style="dy", S=1, initial=(P, P, (0, (0, 0, 0), 0))),
     [("run", Run(stop=1, max_items=3, kill=("wait", 0))), ("new", (P,)), ("run", Run(stop=1, max_items=3))]),
    # TikTok (gallery-dl's marker logic, mirrored by ``run_tt``): an anonymous listing that ended at the cap below
    # 最多 N 条 / inside a date range was never compared with the profile's count; a run whose files all failed (or
    # whose date range held no listed post) decided no marker at all
    ("G-tt-max-above-cap", Config(style="tt", S=1, cap=4, initial=(P,) * 7),
     [("run", Run(stop=1, max_items=8, login=False))]),
    ("G-tt-dated-cap", Config(style="tt", S=1, cap=2, initial=(P,) * 5),
     [("run", Run(stop=1, dfrom=-2, login=False))]),
    ("G-tt-all-failed", Config(style="tt", S=1, initial=((0, (2,), 0),)),
     [("run", Run(stop=1)), ("new", (P, P, P)), ("run", Run(stop=1, max_items=3))]),
    ("G-tt-dated-nothing", Config(style="tt", S=1, cap=3, login=False, initial=(P, (2, (0,), 0), (1, (0,), 0),
                                                                                (2, (0,), 0), (1, (0,), 0),
                                                                                (1, (0,), 0))),
     [("run", Run(stop=1, max_items=2, login=False)), ("run", Run(stop=1, dto=-7, login=False))]),
    # (model) an engine error right after a post that failed to parse: nothing saved, the task shows the error - it
    # owes nothing, like a run killed before it saved a file (the oracle used to owe its range: G)
    ("guard-G-error-saved-nothing", Config(S=1, initial=((0, (0,), F),)),
     [("run", Run(stop=1, interrupt=1)), ("new", (P,)), ("run", Run(stop=1, max_items=1))]),
    # v0.12 (the model-check round of the rounds; a 抖音 wall): an update that reached the cut kept a resting marker
    # only when it got as deep as the deepest full scan without the works on its top that were not complete - a work
    # whose file keeps failing (here; or simply a new one), also below one outside the date range: every such update
    # made the next one a forced full scan, every other run forever (``_next_rounds``: ``listed``; ``failed_before``
    # below alone fixes these four too - it makes the failing work an old one -, new works on top need ``listed``:
    # ``test_new_works_between_updates_keep_a_resting_marker``)
    ("TAIL-dy-wall-update-cut-failing-top", Config(style="dy", S=1, initial=(P,) * 4, wall=1),
     [("run", Run(stop=1)), ("run", Run(stop=1)), ("new", ((0, (0, F), 0),)), ("tail", Run(stop=3))]),
    ("TAIL-dy-wall-update-cut-failing-single", Config(style="dy", S=1, initial=(P, P, (0, (0, F, 0), 0), P, P, P),
                                                      wall=5),
     [("run", Run(stop=1)), ("run", Run(stop=1)), ("new", ((0, (F,), 0),)), ("tail", Run(stop=3))]),
    ("TAIL-dy-wall-update-cut-dated", Config(style="dy", S=1, initial=(P, (2, (F,), 0), P, P, P), wall=3),
     [("run", Run(stop=1)), ("run", Run(stop=1)), ("tail", Run(stop=3, dto=-2))]),
    ("TAIL-dy-wall-update-cut-anon", Config(style="dy", S=1, login=False, initial=((0, (0, F), 0), (0, (F,), 0),
                                                                                    (1, (0,), 0), P), wall=1),
     [("run", Run(stop=0, dto=-1, login=False)), ("tail", Run(login=False))]),
    # ... and such a work counted as a new one on top although its files had failed before: with every work above the
    # cut failing the depth stayed 0, no round ever counted, every run was a forced full scan (``failed_before``)
    ("TAIL-dy-wall-failing-top-never-counts", Config(style="dy", S=1, login=False, initial=(P,), wall=1),
     [("new", ((0, (2,), 0),)), ("new", ((0, (2,), 0), (0, (0, 2, 2), 0))), ("tail", Run(stop=1, login=False))]),
    ("TAIL-dy-wall-top-all-failing", Config(style="dy", S=1, initial=(P,) * 4, wall=1),
     [("run", Run(stop=1)), ("new", ((0, (F,), 0),) * 3), ("tail", Run(stop=1))]),
    # (model) the last run of the tail was the periodic re-check, which may rewrite the marker once (an anonymous one
    # ended at the cap; a counted round dropped a ``limited`` range): the oracle took that for a marker that never
    # settles (TAIL); such a tail now gets one more run
    ("guard-TAIL-recheck-ends-tail-cap", Config(style="dy", S=1, cap=3, initial=(P,) * 4, wall=1),
     [("run", Run(stop=1)), ("run", Run(stop=1)), ("run", Run(stop=1, after=25.0)), ("run", Run(stop=1, after=7.0)),
      ("run", Run(stop=1, after=25.0)), ("wait", 80.0), ("tail", Run(stop=1, login=False))]),
    ("guard-TAIL-recheck-ends-tail-limited", Config(style="dy", S=1, initial=(P, P, (1, (0,), 0), P), wall=1),
     [("run", Run(stop=0, dfrom=0)), ("run", Run(stop=1, after=7.0)), ("run", Run(stop=1, after=25.0)),
      ("run", Run(stop=0, max_items=3)), ("run", Run(stop=1, after=13.0)), ("wait", 80.0), ("tail", Run(stop=1))]),
]

# v0.13: Instagram walls (a 429 on the grid page that starts there).  v0.12.0 reported the cut without a depth: every
# run of the tail was a forced full scan (TAIL; test_ig_walls_were_tail_violations_at_v012 runs them on 69745f2)
IG_WALLS: list = [
    ("TAIL-ig-wall", Config(S=1, initial=(P,) * 6, wall=5), [("tail", Run(stop=1))]),
    ("TAIL-ig-wall-anon", Config(S=1, login=False, initial=(P,) * 5, wall=3), [("tail", Run(stop=1, login=False))]),
    ("TAIL-ig-wall-update-cut-failing-top", Config(S=1, initial=(P,) * 4, wall=1),
     [("run", Run(stop=1)), ("run", Run(stop=1)), ("new", ((0, (0, F), 0),)), ("tail", Run(stop=3))]),
]
REGRESSIONS += IG_WALLS
# v0.16: the same walls answered with the server's field_exception (6c76890 reported no depth: TAIL there)
IG_FIELD_WALLS: list = [(label.replace("ig-wall", "ig-field-wall"), replace(cfg, wall_kind="field"), actions)
                        for label, cfg, actions in IG_WALLS]
REGRESSIONS += IG_FIELD_WALLS

# open cases (strict xfail): TikTok through gallery-dl - a listing cut by a 429 reports no depth (run_gallery_dl's
# rate-cut branch, mirrored by ``run_tt``), so a profile cut at the same page is a forced full scan on every update.
# (gallery-dl's TikTok pagination also swallows a refused listing page into 「failed to retrieve … page N」: such a
# cut reaches the 「列表中断」 branch, where a rate limit cannot be told from other failures)
KNOWN: list = [
    ("TAIL-tt-wall", Config(style="tt", S=1, initial=(P,) * 6, wall=5), [("tail", Run(stop=1))]),
    # (also at v0.12.0) a forced full scan of a 日期范围 whose posts before the wall carry no file (newer than the
    # range, or failing to parse): Instagram counts only posts with files, so the cut is a RateLimitedError without a
    # marker (the scheduler retries) - the ``failed`` marker past the wall forces every run (微博 counts the same way;
    # 抖音 counts every listed work and records the depth).  About 1 in 3 000 sequences that all have an Instagram wall.
    ("TAIL-ig-wall-no-file-before-it", Config(S=1, initial=((0, (0, 0, 2), 0),), wall=1),
     [("new", ((1, (0,), 0),)), ("run", Run(stop=1)), ("new", ((2, (0,), 0), (1, (0,), 0))),
      ("new", ((0, (0,), F), (1, (0,), 0), (0, (0,), 0))), ("tail", Run(stop=1, dto=4))]),
]
KNOWN_WHY = {"TAIL-tt-wall": "gallery-dl 的列表被限流截断时还不记深度（v0.13 顺延）",
             "TAIL-ig-wall-no-file-before-it": "截断前没有带文件的帖子时 Instagram 不写标记（v0.12 起如此）"}


# ====================================================================== tests
@pytest.fixture(autouse=True)
def _real_writes(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    base.set_ignore_deleted(False)
    yield
    base.set_ignore_deleted(False)


@pytest.mark.parametrize("case", REGRESSIONS, ids=[c[0] for c in REGRESSIONS])
def test_regression_examples(case, og_tmp):
    label, cfg, actions = case
    v, _ = execute(cfg, actions, og_tmp / "w")
    assert v is None, f"{label}: {v} at step {v.step}\n{show_case(cfg, actions)}"


@pytest.mark.parametrize("case", [pytest.param(c, id=c[0])
                                  for c in KNOWN])
def test_known_open_cases(case, og_tmp):
    label, cfg, actions = case
    v, _ = execute(cfg, actions, og_tmp / "w")
    assert v is None, f"{label}: {v} at step {v.step}\n{show_case(cfg, actions)}"


def test_the_gate_cases_have_no_instagram_wall(monkeypatch):
    """tests/tools/behaviour_diff.py calls ``random_case(seed, root)``: without ``OG_MODEL_WALLS`` its cases are the
    v0.12 ones (no Instagram wall), so its marker part stays comparable with 69745f2; ``walls=True`` adds them."""
    monkeypatch.delenv("OG_MODEL_WALLS", raising=False)
    plain = [gen_config(random.Random(s)) for s in range(1, 400)]
    walled = [gen_config(random.Random(s), walls=True) for s in range(1, 400)]
    assert not any(c.style == "ig" and c.wall is not None for c in plain)
    assert sum(c.style == "ig" and c.wall is not None for c in walled) > 20
    # everything else is drawn the same way with or without walls
    assert [replace(c, wall=None, wall_kind="429") if c.style == "ig" else c for c in walled] == plain


_V012_PROBE = r'''
import builtins, json, os, socket, sys
from importlib import import_module, util
from pathlib import Path
tree, tests, root, out = sys.argv[1:5]
sys.path[:0] = [tree, tests]
def _blocked(*a, **k):
    raise OSError("network blocked in the marker probe")
socket.socket.connect = socket.create_connection = socket.getaddrinfo = _blocked
from tools.archive_package import package_at, scoped_import_for
product = import_module(package_at(tree))
here = os.path.dirname(os.path.dirname(os.path.abspath(product.__file__)))
assert os.path.normcase(here) == os.path.normcase(os.path.abspath(tree)), here
probe_builtins = {**vars(builtins), "__import__": scoped_import_for(tree)}
for name in ("test_incremental_tiktok", "test_marker_model"):
    spec = util.spec_from_file_location(name, Path(tests) / f"{name}.py")
    module = util.module_from_spec(spec)
    module.__builtins__ = probe_builtins
    sys.modules[name] = module
    spec.loader.exec_module(module)
M = sys.modules["test_marker_model"]
M.base.DRY_RUN = False
res = {}
for label, cfg, actions in M.IG_WALLS:
    v, _ = M.execute(cfg, actions, Path(root) / "w")
    res[label] = v.name if v is not None else ""
json.dump(res, open(out, "w", encoding="utf-8"))
'''


def test_ig_walls_were_tail_violations_at_v012(og_tmp, child_env):
    """The Instagram walls are real regressions: on 69745f2 (``git archive``, tests/tools/behaviour_diff.tree_for_ref)
    every one of them breaks TAIL - a listing cut at the same depth is a forced full scan on every update.  Skipped
    without git / that commit."""
    import importlib.util
    import json
    import subprocess

    tool = Path(__file__).resolve().parent / "tools" / "behaviour_diff.py"
    spec = importlib.util.spec_from_file_location("behaviour_diff_g2", tool)
    bd = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bd                     # (its dataclasses look their module up)
    spec.loader.exec_module(bd)
    try:
        tree = bd.tree_for_ref("69745f2")
    except (bd.GateError, OSError) as e:
        pytest.skip(f"69745f2 is not available here ({e})")
    out = og_tmp / "res.json"
    env = child_env()
    env.pop("PYTHONPATH", None)                     # (the old tree only)
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", _V012_PROBE, str(tree), str(Path(__file__).parent),
                        str(og_tmp / "old"), str(out)], cwd=og_tmp, env=env, capture_output=True, timeout=300)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")[-3000:]
    assert json.loads(out.read_text("utf-8")) == {label: "TAIL" for label, _, _ in IG_WALLS}


def test_finish_listing_waits_for_the_downloads_still_running(og_tmp):
    """G-kill-before-settle-allowed as a unit: while files of the task still download, ``finish_listing`` leaves the
    marker the listing started with (the worker may be killed before they end); ``settle_listings`` decides."""
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    assert common.mark_allowed(folder)
    em = Emitter(io.StringIO())
    spec = TaskSpec(url="https://x.com/someone", platform="x", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(stop_on_existing=2))
    assert common.make_streak(spec, em, folder).limit == 0
    em.add_total(1)                                        # the allowed work is queued, its download still running
    finish_listing(em, folder, complete=True)
    assert IncompleteMarker(folder).read()["kind"] == common.ALLOWED, "a kill right now must not lose the work"
    em.file("ok", str(folder / "20260101_abc123_1.jpg"))
    common.settle_listings(em)
    assert not IncompleteMarker(folder).exists()
    # an interrupted listing is written at once
    em = Emitter(io.StringIO())
    common.make_streak(spec, em, folder)
    em.add_total(1)
    finish_listing(em, folder, complete=False, reason="rate_limited: 模型")
    assert IncompleteMarker(folder).read()["kind"] == common.INTERRUPTED


def test_a_post_that_fails_to_parse_does_not_hide_a_running_download(og_tmp):
    """``guard`` announces the post it skips (``add_total``) like every file: ``finish_listing`` still sees the
    download running beside it.  Here the post fails a second time while the allowed work downloads - the decision
    (``gaveup``, which forces nothing) used to be written at once, and a kill right then lost the allowed work."""
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    IncompleteMarker(folder).set("1 个文件下载失败", common.FAILED, 1, ["p000"])
    assert common.mark_allowed(folder)
    em = Emitter(io.StringIO())
    spec = TaskSpec(url="https://x.com/someone", platform="x", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(stop_on_existing=2))
    assert common.make_streak(spec, em, folder).limit == 0
    with common.guard(em, "p000"):
        raise ValueError("模型：作品数据异常")
    em.add_total(1)                                        # the allowed work is queued, its download still running
    finish_listing(em, folder, complete=True)
    assert IncompleteMarker(folder).read()["kind"] == common.ALLOWED, "a kill right now must not lose the work"
    em.file("ok", str(folder / "20260101_abc123_1.jpg"))
    common.settle_listings(em)
    st = IncompleteMarker(folder).read()
    assert st["kind"] == GAVEUP and st["failed"] == ["p000"]


def _world(cfg: Config, root: Path) -> World:
    """A world to drive step by step (``apply`` checks the invariants after every step)."""
    root.mkdir(parents=True)
    base._deleted_cache.clear()
    return World(root, cfg)


def _said(ctx: Ctx, level: str) -> list:
    return [parse_line(x).get("msg") or "" for x in ctx.text.splitlines() if parse_line(x).get("level") == level]


@pytest.mark.parametrize("style", ["ig", "dy", "tt"])
def test_a_limited_run_never_revives_given_up_files(style, og_tmp):
    """Two files that fail for good are given up after two scans.  A 最多 2 条 run then retries the one inside its
    range (it is missing, the incremental walk reaches it) and not the other: the marker stays ``gaveup``.  It used
    to turn ``failed`` again (the other file counted as 'not retried'), so after every such run the next run without
    limits was a forced full scan (alternating runs; TAIL repeats one kind of run only)."""
    w = _world(Config(style=style, S=1, initial=((0, (F,), 0), P, (0, (0, 0, F), 0), P)), og_tmp / "w")
    apply(w, ("run", Run(stop=1)))
    apply(w, ("run", Run(stop=1)))
    assert IncompleteMarker(w.folder).read()["kind"] == GAVEUP
    for i in range(3):
        apply(w, ("run", Run(stop=1, max_items=2, seed=i)))
        assert IncompleteMarker(w.folder).read()["kind"] == GAVEUP
        assert not apply(w, ("run", Run(stop=1, seed=i))).forced


def test_a_limited_run_that_gives_up_what_it_retried_says_so(og_tmp):
    """GIVEUP-unretried-ig with the retried file failing for good: the 最多 2 条 run gives it up inside its range but
    keeps ``failed`` for the file beyond it.  It warns once that it gives the retried file up (then says it quietly),
    as a kept marker does - not 「下次运行将完整扫描一次以补齐」 on every run, as the next limited run is not forced."""
    w = _world(Config(S=1, initial=((0, (F,), 0), P, (0, (0, 0, F), 0))), og_tmp / "w")
    a, b = "20260601_p000_1.jpg", "20260601_p002_3.jpg"
    apply(w, ("run", Run(stop=1)))
    ctx = apply(w, ("run", Run(stop=1, max_items=2)))
    st = IncompleteMarker(w.folder).read()
    assert st["kind"] == common.FAILED and set(st["failed"]) == {a, b} and st["limited"] == [(2, "", "")]
    assert f"以下 1 个文件连续 2 次扫描都下载失败，不再为它们强制完整扫描：{a}" in _said(ctx, "warn")
    assert "下次运行将完整扫描一次以补齐" not in ctx.text
    ctx = apply(w, ("run", Run(stop=1, max_items=2, seed=1)))
    assert not ctx.forced and f"这些文件之前已多次下载失败，不再为它们强制完整扫描：{a}" in _said(ctx, "info")
    assert "下次运行将完整扫描一次以补齐" not in ctx.text
    ctx = apply(w, ("run", Run(stop=1)))                   # the run without limits retries b as well
    assert ctx.forced and IncompleteMarker(w.folder).read()["kind"] == GAVEUP


def test_dy_update_stopped_before_the_cap_keeps_the_logged_in_ranges(og_tmp):
    """``DouyinEngine._close_listing``: an anonymous update that 「只补新内容」 ended before Douyin's limit keeps the
    known cap (``keep_cap``) instead of reporting it again: the new work it saved lay above its stop, so the range a
    logged-in 最多 3 条 run scanned stays covered (as a listing cut at the cap it dropped that range: GLIM's rule
    for new works past the cap, one more forced scan)."""
    w = _world(Config(style="dy", S=1, cap=4, login=False, initial=(P,) * 6), og_tmp / "w")
    for a in [("run", Run(stop=1, login=False)), ("run", Run(stop=1, max_items=3)), ("new", (P,)),
              ("run", Run(stop=1, login=False))]:
        apply(w, a)
    assert mstate(w.folder) == ("cap", frozenset(), "", None, ((3, "", ""),), ())
    assert not apply(w, ("run", Run(stop=1, max_items=3))).forced


# ------------------------------------------------------------ the gallery-dl call site itself (``run_tt`` mirrors it)
site = TIT.site


def test_gallery_dl_files_that_all_failed_keep_the_marker(site, og_tmp, monkeypatch):
    """G-tt-all-failed on ``run_gallery_dl``: nothing saved, nothing on disk, every file failed - the folder still
    gets ``failed`` (it used to return before any marker decision: X's profile path then finished the task as it was,
    and a later 最多 N 条 run stopped above those files).  TikTok raises 「未获取到任何文件」 afterwards."""
    def fail(self, urls, path, headers=None, size=None):
        raise ConnectionResetError("模型：连接被重置")

    monkeypatch.setattr(base.MediaDownloader, "fetch", fail)
    spec = TaskSpec(url=f"https://www.tiktok.com/@{TIT.USER}", platform="tiktok", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(sleep=0, timeout=5, file_workers=2, chunks=1, stop_on_existing=10,
                                        max_items=2))
    em = Emitter(TIT.Recorder())
    with pytest.raises(common.TransientError):
        TIT.TikTokEngine().run(spec, em)
    st = IncompleteMarker(og_tmp / "tiktok" / TIT.USER).read()
    assert em.ok + em.skip == 0 and em.fail > 0
    assert st["kind"] == common.FAILED and len(st["failed"]) == em.fail


def test_tiktok_dated_run_that_ended_before_its_range_reports_the_cap(site, og_tmp):
    """G-tt-dated-nothing on ``run_gallery_dl``: the anonymous listing ended (40 of 500: the platform's cap) before
    any post of the 日期范围 - it is still compared with the profile's count, and the folder remembers the cap."""
    site.video_count = 500
    em, rec = TIT.run(og_tmp, incremental=0, date_to="20000101")
    assert em.ok + em.skip + em.fail == 0
    assert "TikTok 未登录只列出 40 / 500 个作品" in rec.logs() and em.incomplete
    assert IncompleteMarker(og_tmp / "tiktok" / TIT.USER).read()["kind"] == common.CAP


# ------------------------------------------------------------ v0.12 rounds (common._next_rounds), unit level
HOUR = 3600


class _Clock:
    def __init__(self, t: float = START_TIME):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def add(self, hours: float) -> None:
        self.t += int(hours * HOUR)


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(common, "clock", c)
    return c


def _folder(og_tmp) -> Path:
    folder = og_tmp / "douyin" / "someone"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _round(folder: Path, cut: Optional[int] = None, fresh: int = 0, stop: int = 10, max_items=None,
           failed: tuple = (), depth_obj: bool = True):
    """One run of ``folder``'s listing the way the engines report it: ``plan_scan``, then a complete listing
    (``cut`` None) or one the platform cut after ``cut`` posts, the newest ``fresh`` of them new (``ListDepth``).
    Returns (plan, log text)."""
    em = Emitter(io.StringIO())
    spec = TaskSpec(url="https://www.douyin.com/user/x", platform="douyin", kind="profile",
                    out_dir=str(folder.parent.parent), options=TaskOptions(stop_on_existing=stop, max_items=max_items))
    plan = common.plan_scan(spec, em, folder, logged_in=False)
    for name in failed:
        em.add_total(1)
        em.file("fail", str(folder / name), "HTTP 500（测试）")
    if cut is None:
        finish_listing(em, folder, complete=True)
    else:
        d = common.ListDepth()
        for i in range(cut):
            d.post(i >= fresh)
        common.listing_interrupted(em, folder, common.RateLimitedError("抖音接口被风控（测试）"), 1, "作品列表",
                                   depth=d if depth_obj else d.value)
    common.settle_listings(em)
    return plan, em._stream.getvalue()


def _st(folder: Path) -> dict:
    return IncompleteMarker(folder).read()


def test_new_works_on_top_are_no_progress(og_tmp, clock):
    """Critique 3: a forced scan that saved 2 new works on top and was cut at the same depth is a round without
    progress (counting saved files would have called it progress)."""
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    _round(folder, cut=60)
    st = _st(folder)
    assert (st["depth"], st["listed"], st["stuck"], st["round_at"]) == (60, 60, 1, clock.t) and not st["recheck"]
    clock.add(7)
    plan, _ = _round(folder, cut=62, fresh=2)                 # 2 new works on top, cut at the same place
    assert plan.forced
    st = _st(folder)
    assert st["stuck"] == 2 and st["depth"] == 60 and st["recheck"] == int(clock.t) + 7 * 86400


def test_retries_of_one_update_are_one_round_then_a_full_scan_every_seven_days(og_tmp, clock):
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    plan, text = _round(folder, cut=60)                      # round 1
    assert plan.forced and "处被截断：记下这个深度" in text
    for minutes in (5, 20):                                   # the scheduler's automatic retries of that update
        clock.t += minutes * 60
        plan, _ = _round(folder, cut=60)
        assert plan.forced and _st(folder)["stuck"] == 1, "a retry within 6 hours is the same round"
    clock.add(6)
    plan, text = _round(folder, cut=60)                       # round 2, 6 hours after round 1
    assert plan.forced
    st = _st(folder)
    assert st["stuck"] == 2 and common._resting(st)
    due = time.strftime("%Y-%m-%d", time.localtime(st["recheck"]))
    assert f"下次完整扫描：{due}" in text and "连续 2 轮停在约第 60 个作品" in text
    # the updates of the next 7 days are incremental, and say why
    for day in range(1, 7):
        clock.add(24)
        plan, text = _round(folder)
        assert not plan.forced and plan.limit == 10, f"day {day}"
        assert "每 7 天完整扫描一次" in text and due in text
        assert common._resting(_st(folder)), "an incremental update keeps the resting marker"
    clock.add(26)                                             # day 8: the re-check is due
    em = Emitter(io.StringIO())
    spec = TaskSpec(url="u", platform="douyin", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(stop_on_existing=10))
    plan = common.plan_scan(spec, em, folder, logged_in=False)
    assert plan.forced and "本次是定期的完整扫描" in common.full_scan_note(folder)
    common.listing_interrupted(em, folder, common.RateLimitedError("风控（测试）"), 3, depth=60)
    st = _st(folder)
    assert st["stuck"] == 3 and st["recheck"] == int(clock.t) + 7 * 86400, "the next re-check 7 days later"


def test_getting_deeper_starts_over(og_tmp, clock):
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    _round(folder, cut=60)
    clock.add(7)
    _round(folder, cut=60)
    assert common._resting(_st(folder))
    clock.add(8 * 24)                                         # the re-check
    _, text = _round(folder, cut=90)
    st = _st(folder)
    assert (st["depth"], st["stuck"], st["recheck"]) == (90, 0, 0) and "翻得更深" in text
    assert IncompleteMarker(folder).forces_full_scan(), "deeper: every run scans everything again until the end"
    clock.add(7)
    _round(folder, cut=90)
    assert _st(folder)["stuck"] == 1 and not common._resting(_st(folder))
    # a full scan that reaches the end clears the marker
    _round(folder)
    assert not IncompleteMarker(folder).exists()


def test_a_fetched_failed_post_on_top_is_no_progress(og_tmp, clock):
    """The posts listed must grow too (``listed``): a missing top post fetched now raises the corrected depth only."""
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    _round(folder, cut=5, fresh=1)                            # depth 4 (the top post was missing), listed 5
    clock.add(7)
    _round(folder, cut=5, fresh=0)                            # depth 5, listed 5: no progress
    st = _st(folder)
    assert st["stuck"] == 2 and (st["depth"], st["listed"]) == (5, 5)


def test_depth_zero_and_cuts_without_depth_never_count(og_tmp, clock):
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    _round(folder, cut=30, fresh=30)                          # the first page refused / only new works: depth 0
    assert _st(folder)["depth"] is None and _st(folder)["stuck"] == 0
    _round(folder, cut=60)
    clock.add(7)
    _round(folder, cut=60)
    rest = _st(folder)
    assert common._resting(rest)
    # the worker's fallback (_listing_cut: finish_listing without a depth): forced next time, nothing reset
    em = Emitter(io.StringIO())
    finish_listing(em, folder, complete=False, reason="transient: 测试")
    st = _st(folder)
    assert (st["depth"], st["stuck"], st["round_at"]) == (rest["depth"], rest["stuck"], rest["round_at"])
    assert not st["recheck"] and IncompleteMarker(folder).forces_full_scan()


@pytest.mark.parametrize("reason", [common.CUT_SHORT_REASON, common.LOCAL_CUT_REASON])
def test_cut_short_markers_force_the_next_scan_but_count_and_reset_nothing(og_tmp, clock, reason):
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    _round(folder, cut=60)
    clock.add(7)
    _round(folder, cut=60)
    rest = _st(folder)
    assert common._resting(rest) and not IncompleteMarker(folder).forces_full_scan()
    assert common.mark_cut_short(folder, reason)               # 暂停 / 取消 / 看门狗 / 本机问题
    st = _st(folder)
    assert IncompleteMarker(folder).forces_full_scan() and not st["recheck"]
    assert (st["depth"], st["listed"], st["stuck"], st["round_at"]) == \
        (rest["depth"], rest["listed"], rest["stuck"], rest["round_at"])
    # the forced scan is cut at the same depth again: no progress, resting again for 7 days
    clock.add(7)
    plan, _ = _round(folder, cut=60)
    assert plan.forced and common._resting(_st(folder)) and _st(folder)["stuck"] == 3


def test_an_incremental_run_cut_above_the_recorded_depth_forces_the_next_run(og_tmp, clock):
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    _round(folder, cut=60)
    clock.add(7)
    _round(folder, cut=60)
    clock.add(10)
    plan, _ = _round(folder, cut=20, fresh=20)                # incremental, 20 new works, cut: a new gap above
    assert not plan.forced and not common._resting(_st(folder)) and IncompleteMarker(folder).forces_full_scan()
    clock.add(10)
    _round(folder, cut=60)                                    # forced, cut at the same depth: resting again
    assert common._resting(_st(folder))
    clock.add(10)
    plan, _ = _round(folder, cut=70, fresh=5)                 # incremental, cut deeper than recorded: still resting
    assert not plan.forced and common._resting(_st(folder))


def test_an_update_cut_where_the_full_scans_are_keeps_the_rest(og_tmp, clock):
    """Model check v0.12 (TAIL): an update that reaches the cut with a new work on its top (or one whose file keeps
    failing) lists as many works as the full scans did: it looked at everything above the place they get to, so the
    marker keeps resting.  It used to compare the depth without that work (one less than recorded) and force the next
    run: every other update a forced full scan, forever.  Cut above that place, or among new works only (no work that
    was there before), the next run is still forced."""
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    _round(folder, cut=60)
    clock.add(7)
    _round(folder, cut=60)
    rest = _st(folder)
    assert common._resting(rest)
    for _ in range(3):
        clock.add(8)
        plan, _ = _round(folder, cut=60, fresh=1)            # incremental, a new work on top, cut at the same place
        assert not plan.forced and _st(folder)["recheck"] == rest["recheck"] and common._resting(_st(folder))
    for cut, fresh in ((59, 1), (60, 60)):
        clock.add(8)
        _round(folder, cut=cut, fresh=fresh)                  # cut above it / reached no work that was there before
        assert not common._resting(_st(folder)) and IncompleteMarker(folder).forces_full_scan(), (cut, fresh)
        clock.add(8)
        plan, _ = _round(folder, cut=60)                      # forced, cut at the same depth: resting again
        assert plan.forced and common._resting(_st(folder))


@pytest.mark.parametrize("fails", [0, F], ids=["new-works", "new-works-failing"])
def test_new_works_between_updates_keep_a_resting_marker(fails, og_tmp, monkeypatch):
    """The same through the 抖音 listing (``run_dy``): the author posts a work between two updates that reach the cut
    (「只补新内容」 3, the cut after 3 works).  Once the listing rests, no update is a forced full scan - they used to
    alternate (. F . F ...); with new works that keep failing, every update from the 4th on was one once the cut held
    only works that had failed before (depth 0: ``failed_before``)."""
    w = _world(Config(style="dy", S=3, initial=(P,) * 6, wall=1), og_tmp / "w")
    monkeypatch.setattr(common, "clock", lambda: w.now)
    for after in (0.0, 7.0, 7.0):
        apply(w, ("run", Run(stop=3, after=after)))
    assert common._resting(IncompleteMarker(w.folder).read(), w.now)
    forced = []
    for i in range(8):
        apply(w, ("new", ((1, (fails,), 0),)))
        forced.append(apply(w, ("run", Run(stop=3, after=8.0, seed=i))).forced)
    assert forced == [False] * 8 and common._resting(IncompleteMarker(w.folder).read(), w.now)


def test_a_work_whose_files_failed_before_is_no_new_work_on_top(og_tmp):
    """Model check v0.12 (TAIL): ``ListDepth`` took every work whose files were not all on disk for a new one on top,
    also one whose files had failed before; with every work above the cut failing, the depth stayed 0, no round ever
    counted and every run was a forced full scan.  ``failed_before``: the marker the listing started from names a file
    of it (``<date>_<id>_…``) or its id."""
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）", failed=["20260101_7301_1.mp4", "7302"])
    em = Emitter(io.StringIO())
    spec = TaskSpec(url="https://www.douyin.com/user/x", platform="douyin", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(stop_on_existing=10))
    assert not common.failed_before(em, folder, "7301"), "no listing of this task yet"
    assert common.plan_scan(spec, em, folder, logged_in=True).forced
    assert common.failed_before(em, folder, "7301") and common.failed_before(em, folder, "7302")
    assert not any(common.failed_before(em, folder, x) for x in ("730", "7303", "", None))
    d = common.ListDepth()
    for n_files, n_existing, failed in ((1, 0, False), (1, 0, True), (2, 1, False), (1, 1, False)):
        d.post(common.ListDepth.had(n_files, n_existing, failed))
    assert (d.value, d.listed) == (3, 4), "only the new work on top is no progress"
    assert common.ListDepth.had(0, 0, True) is None


def test_an_incremental_run_keeps_a_gaveup_marker(og_tmp, clock):
    """v0.11 lost a ``gaveup`` marker to the first 「只补新内容」 run (it stopped at existing works before the given-up
    file): the next deeper run tried the file again and forced one more full scan before giving up again."""
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("1 个文件下载失败", GAVEUP, 2, ["20200101_1_1.mp4"])
    plan, _ = _round(folder)
    assert not plan.forced and _st(folder)["kind"] == GAVEUP and _st(folder)["failed"] == ["20200101_1_1.mp4"]
    # the given-up file is there now (a run that reached it fetched it): the next incremental run clears the marker
    (folder / "20200101_1_1.mp4").write_bytes(b"x")
    _round(folder)
    assert not IncompleteMarker(folder).exists()
    # a whole post given up (named by its id): a file of that post on disk means it came through
    IncompleteMarker(folder).set("1 个文件下载失败", GAVEUP, 2, ["7300000000000000038"])
    _round(folder)
    assert _st(folder)["kind"] == GAVEUP
    (folder / "20260101_7300000000000000038_1.mp4").write_bytes(b"x")
    _round(folder)
    assert not IncompleteMarker(folder).exists()


def test_failures_of_a_cut_run_stay_on_record(og_tmp, clock):
    """An interrupted marker keeps the failed files with their rounds: a listing that is cut on some runs and
    complete on others still gives a file up after GIVE_UP_ROUNDS failures (it used to start over at every cut)."""
    folder = _folder(og_tmp)
    name = "20260101_9_1.jpg"
    _round(folder, failed=(name,))
    assert _st(folder)["kind"] == common.FAILED and _st(folder)["rounds"] == 1
    _round(folder, cut=60, failed=(name,))
    st = _st(folder)
    assert st["kind"] == common.INTERRUPTED and st["failed"] == [name] and st["rounds"] == 2
    _round(folder, stop=0, failed=(name,))
    assert _st(folder)["kind"] == GAVEUP


def test_round_fields_survive_a_marker_rewrite_and_a_set_back_clock(og_tmp, clock):
    folder = _folder(og_tmp)
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    _round(folder, cut=60)
    clock.add(7)
    _round(folder, cut=60)
    st = _st(folder)
    text = IncompleteMarker(folder).text()
    assert "depth: 60" in text and "stuck: 2" in text and f"recheck: {st['recheck']}" in text
    assert IncompleteMarker.parse(text)["recheck"] == st["recheck"]
    # a clock set back by a year never stops the re-check for longer than RECHECK_DAYS
    clock.t -= 365 * 86400
    assert not common._resting(_st(folder)) and IncompleteMarker(folder).forces_full_scan()


def test_listing_interrupted_raises_this_machines_problems_without_a_marker(og_tmp, clock):
    folder = _folder(og_tmp)
    em = Emitter(io.StringIO())
    dns = ("HTTPSConnectionPool(host='www.douyin.com', port=443): Max retries exceeded (Caused by "
           "NameResolutionError(\"Failed to resolve 'www.douyin.com' ([Errno 11001] getaddrinfo failed)\"))")
    for err, cls in ((common.DiskFullError("磁盘空间不足"), common.DiskFullError),
                     (OSError(28, "No space left on device"), common.DiskFullError),
                     (common.TransientError(f"抖音接口请求失败: 网络错误 ConnectionError: {dns}"),
                      common.NetworkDownError),
                     (common.RateLimitedError(f"B站风控暂时拦截了投稿列表请求（{dns}）"), common.NetworkDownError)):
        with pytest.raises(cls) as ei:
            common.listing_interrupted(em, folder, err, 5, depth=40)
        assert "getaddrinfo" in str(ei.value) or "28" in str(ei.value) or "磁盘" in str(ei.value)
    assert not IncompleteMarker(folder).exists() and not em.incomplete
    # an engine's own NeedLogin is no local problem whatever it says
    assert common.local_error(common.NeedLogin(f"需要登录 {dns}")) is None


def test_guard_raises_this_machines_problems(og_tmp):
    em = Emitter(io.StringIO())
    with pytest.raises(common.DiskFullError):
        with common.guard(em, "p1"):
            raise OSError(28, "No space left on device")
    assert em.fail == 0 and not em.failed, "a full disk is no failed post"
    with common.guard(em, "p2"):
        raise ValueError("意外的数据")
    assert em.fail == 1 and em.failed == ["p2"]


def test_random_sequences(og_tmp):
    runs = int(os.environ.get("OG_MODEL_RUNS", "100"))
    first = int(os.environ.get("OG_MODEL_SEED", "1"))
    for seed in range(first, first + runs):
        cfg, v, actions = random_case(seed, og_tmp / "w", walls=True)
        if v is not None:
            scfg, sacts = shrink(cfg, actions, v.name, og_tmp / "s", budget=60.0)
            sv, _ = execute(scfg, sacts, og_tmp / "s")
            pytest.fail(f"seed {seed}: {v} at step {v.step}\nshrunk: {sv}\n{show_case(scfg, sacts)}")


# ====================================================================== exploration
def main(argv: list) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--shrink", type=float, default=90.0, help="seconds per shrink")
    ap.add_argument("--max-reports", type=int, default=12)
    ap.add_argument("--no-walls", action="store_true", help="no Instagram walls (the gate's default cases)")
    args = ap.parse_args(argv)
    base.DRY_RUN = False
    root = _SCRATCH / f"w{os.getpid()}"
    seen: dict = {}
    t0 = time.monotonic()
    names: Counter = Counter()
    for seed in range(args.seed, args.seed + args.runs):
        cfg, v, actions = random_case(seed, root / "g", walls=not args.no_walls)
        if v is None:
            continue
        names[v.name] += 1
        if len(seen) >= args.max_reports or names[v.name] > 3:
            continue
        scfg, sacts = shrink(cfg, actions, v.name, root / "s", budget=args.shrink)
        sv, _ = execute(scfg, sacts, root / "s")
        key = (v.name, show_case(scfg, sacts))
        if key in seen:
            continue
        seen[key] = seed
        print(f"=== seed {seed}: {v}\n--- shrunk ({len(sacts)} actions): {sv}\n{show_case(scfg, sacts)}\n", flush=True)
    print(f"{args.runs} sequences in {time.monotonic() - t0:.1f}s; violations: {dict(names)}")
    shutil.rmtree(root, ignore_errors=True)
    return 1 if names else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

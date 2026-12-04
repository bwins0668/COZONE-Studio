"""v0.12 G3 「本机问题不当平台问题」, the disk side (offline; disk_usage / root checks are always stubbed or local).

* MediaDownloader against a 127.0.0.1 server whose ``.part`` writes raise ENOSPC: the
  first file that cannot be written is requested once, without back-off, the rest of the pool is not requested at all,
  every such file is a ``local`` failure (never in ``Emitter.failed``) and the downloader raises ``DiskFullError``;
  the 保留空间 check before each file (with the size the server tells), and numbers that cannot be read never stop it
* the real ``run_worker`` with a 微博-style listing that hits a full disk half-way (also inside
  ``except LISTING_ERRORS``): the author folder gets the ``LOCAL_CUT_REASON`` marker (``interrupted``, never ``failed``
  / ``gaveup``, no round), the next run scans everything, the error event is kind ``local`` / ``disk``
* real gallery-dl on the fake tiktok.com of test_incremental_tiktok:
  「磁盘空间不足」, never 「地区限制 / Cookie」; yt-dlp's "No space left on device" likewise
* the scheduler's disk gate (``_run`` faked, ``_tick`` / ``_finish`` driven by hand, fake clock): a full disk parks the
  task (QUEUED, no retry used, announced once, never a platform failure), space back (保留空间 + 1 GB) -> it starts;
  no start below 保留空间; unreadable numbers never hold anything back; three full disks at the very start -> FAILED
  kind local; a drive whose numbers contradict the failure is tried again hourly; 「仍然继续」; slow ``disk_usage`` /
  root checks never hold the lock and are cached
* (review) a file the 保留空间 check refused is not called a full disk (it waits the same way), a ``.part`` of an
  earlier run survives that refusal, and a task added while the gates probe does not start past a closed gate
* the GUI: the notice (key ``local:disk``, its three buttons), 「仍然继续」, the settings dialog's 保留空间
* (integration) a disk / drive gate nobody waits at any more is dropped and the next shortage is told again; one
  shortage is never told twice (the hourly retry, a task still running, 「仍然继续」); every disk / drive episode pops
  a balloon, also the second of a day, a network outage at most once a day (the history counts each, ×N);
  「仍然继续」 with nothing waiting says what it did; the end of a problem is told once (``on_local_over``) and its
  warning leaves the bar; a file too big for the reserve three times stops with a text that says so
"""
from __future__ import annotations

import errno
import io
import json
import shutil
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from cozone.core import scheduler as S
from cozone.core import task_state as TS
from cozone.core import worker
from cozone.core.errors import DiskFullError, ErrorKind, LocalError, kind_from_event
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common

GB = TS.GB
MB = 1024 * 1024
BODY = b"\xff\xd8" + b"x" * (300 * 1024)
DISK_MSG = "OSError: [Errno 28] No space left on device"


@pytest.fixture(autouse=True)
def _real_writes(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)


def _wait(pred, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _usage(free: float, total: float = 100 * GB):
    return SimpleNamespace(total=int(total), used=int(total - free), free=int(free))


@pytest.fixture
def disk(monkeypatch):
    """``disk(free=…, total=…)`` / ``disk(error=True)``: what shutil.disk_usage says from now on (every drive)."""
    state = {"usage": None, "error": False, "calls": 0}

    def fake(path):
        state["calls"] += 1
        if state["error"]:
            raise OSError(21, "设备未就绪。")
        return state["usage"]

    def set_(free: float = 50 * GB, total: float = 100 * GB, error: bool = False):
        state["usage"], state["error"] = _usage(free, total), error

    set_()
    monkeypatch.setattr(shutil, "disk_usage", fake)
    set_.state = state
    return set_


# ====================================================================== a 127.0.0.1 file server
class _Site:
    def __init__(self):
        self.hits: Counter = Counter()
        self.port = 0

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.port}/{name}"


@pytest.fixture(scope="module")
def site():
    s = _Site()

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            s.hits[self.path] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            try:
                self.wfile.write(BODY)
            except OSError:
                pass

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    s.port = srv.server_address[1]
    yield s
    srv.shutdown()


class _FullFile:
    """A ``.part`` opened on a full disk: every write raises ENOSPC (what os.write of a full volume raises)."""

    def __init__(self, f):
        self.f = f

    def write(self, b):
        raise OSError(errno.ENOSPC, "No space left on device")

    def __getattr__(self, name):
        return getattr(self.f, name)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.f.close()


@pytest.fixture
def full_disk(monkeypatch):
    """``full_disk(after=N)``: the first N ``.part`` files are written normally, every later one hits a full disk;
    ``full_disk(None)``: room again.  Returns the list of back-off sleeps the downloader asked for."""
    real_open = open
    state = {"after": None, "parts": 0}
    lock = threading.Lock()

    def fake_open(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        if str(file).endswith(".part") and any(c in mode for c in "wa+"):
            with lock:
                state["parts"] += 1
                full = state["after"] is not None and state["parts"] > state["after"]
            if full:
                return _FullFile(f)
        return f

    def set_(after=0):
        state["after"], state["parts"] = after, 0

    monkeypatch.setattr(base, "open", fake_open, raising=False)
    sleeps: list = []
    monkeypatch.setattr(base, "_retry_sleep", lambda attempt, retry_after=None: sleeps.append(attempt))
    set_.sleeps = sleeps
    return set_


def _spec(out: Path, **opts) -> TaskSpec:
    o = dict(file_workers=1, chunks=1, timeout=5, sleep=0)
    o.update(opts)
    return TaskSpec(url="https://weibo.com/u/2803301701", platform="weibo", kind="profile", out_dir=str(out),
                    options=TaskOptions(**o))


def _events(buf: io.StringIO) -> list[dict]:
    return [parse_line(ln) for ln in buf.getvalue().splitlines()]


# ====================================================================== MediaDownloader (e3)
@pytest.mark.parametrize("workers", [1, 4])
def test_a_full_disk_is_requested_once_without_back_off_and_stops_the_pool(site, og_tmp, full_disk, workers):
    full_disk(after=0)
    site.hits.clear()
    folder = og_tmp / "weibo" / "someone"
    buf = io.StringIO()
    em = Emitter(buf)
    dl = base.MediaDownloader(_spec(og_tmp, file_workers=workers), em)
    added = 0
    with pytest.raises(DiskFullError) as ei:
        try:
            for i in range(6):
                dl.add(site.url(f"a{i}.jpg"), folder / f"2024010{i}_W{i}abc_1.jpg")
                added += 1
        finally:
            dl.wait()
    assert "磁盘空间不足" in str(ei.value) and ei.value.local == "disk"
    assert full_disk.sleeps == [], "no back-off for a full disk"
    assert max(site.hits.values()) == 1, "every file at most one request"
    assert sum(site.hits.values()) <= workers, "the rest of the pool is not requested at all"
    fails = [e for e in _events(buf) if e.get("t") == "file" and e.get("status") == "fail"]
    assert len(fails) == added and all(e.get("local") is True for e in fails)
    assert em.failed == [] and em.local_fail == added and em.ok == 0
    assert isinstance(em.local_error, DiskFullError)
    # (single-stream files: v0.14 still removes their .part; only a sparse chunked .part keeps its data and chunk
    # table on a full disk - the declared change, pinned in tests/test_downloader_v014.py)
    assert not list(folder.glob("*.part*")), "no .part left behind (it only took the space)"
    with pytest.raises(DiskFullError):
        dl.add(site.url("late.jpg"), folder / "late.jpg")          # the task is stopped


def test_the_reserve_is_checked_before_each_file(site, og_tmp, disk, full_disk):
    full_disk(None)
    site.hits.clear()
    folder = og_tmp / "weibo" / "someone"
    # 7 MB free, 8 MB to keep: not even a request
    disk(free=7 * MB, total=100 * MB)
    em = Emitter(io.StringIO())
    dl = base.MediaDownloader(_spec(og_tmp, min_free_mb=8), em)
    with pytest.raises(DiskFullError) as ei:
        dl.fetch(site.url("r0.jpg"), folder / "r0.jpg")
    assert "剩余" in str(ei.value) and "保留" in str(ei.value) and sum(site.hits.values()) == 0
    # 8.2 MB free: room before the request, but not for the 0.3 MB the server announces
    disk(free=8.2 * MB, total=100 * MB)
    dl = base.MediaDownloader(_spec(og_tmp, min_free_mb=8), Emitter(io.StringIO()))
    with pytest.raises(DiskFullError) as ei:
        dl.fetch(site.url("r1.jpg"), folder / "r1.jpg")
    assert "这个文件需要" in str(ei.value) and site.hits["/r1.jpg"] == 1
    assert not (folder / "r1.jpg").exists() and not (folder / "r1.jpg.part").exists()
    # enough room: downloaded
    disk(free=50 * MB, total=100 * MB)
    dl = base.MediaDownloader(_spec(og_tmp, min_free_mb=8), Emitter(io.StringIO()))
    dl.fetch(site.url("r2.jpg"), folder / "r2.jpg")
    assert (folder / "r2.jpg").read_bytes() == BODY


def test_a_part_of_an_earlier_run_survives_a_reserve_refusal(site, og_tmp, disk, full_disk):
    """(review) The 保留空间 check refuses a file before a byte of this attempt is written: the ``.part`` an earlier run
    left is the resume point and stays (it used to be deleted, so the file started from zero next time)."""
    full_disk(None)
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    part = folder / "r3.jpg.part"
    part.write_bytes(BODY[:100 * 1024])
    (folder / "r3.jpg.part.json").write_text(json.dumps({"total": len(BODY)}), "utf-8")
    disk(free=8.2 * MB, total=100 * MB)
    dl = base.MediaDownloader(_spec(og_tmp, min_free_mb=8), Emitter(io.StringIO()))
    with pytest.raises(DiskFullError) as ei:
        dl.fetch(site.url("r3.jpg"), folder / "r3.jpg")
    assert TS.RESERVE_TAG in str(ei.value)
    assert part.read_bytes() == BODY[:100 * 1024] and (folder / "r3.jpg.part.json").exists()
    disk(free=50 * MB, total=100 * MB)                                 # room again: it is downloaded
    base.MediaDownloader(_spec(og_tmp, min_free_mb=8), Emitter(io.StringIO())).fetch(site.url("r3.jpg"),
                                                                                     folder / "r3.jpg")
    assert (folder / "r3.jpg").read_bytes() == BODY and not part.exists()


@pytest.mark.parametrize("numbers", ["error", "free>total", "total0"])
def test_numbers_that_cannot_be_read_never_stop_a_download(site, og_tmp, disk, full_disk, numbers):
    full_disk(None)
    if numbers == "error":
        disk(error=True)
    elif numbers == "free>total":
        disk(free=900 * GB, total=100 * GB)                           # E: on this PC: a virtual / cloud drive
    else:
        disk(free=0, total=0)
    assert TS.free_space(og_tmp) is None
    dl = base.MediaDownloader(_spec(og_tmp, min_free_mb=2048), Emitter(io.StringIO()))
    name = f"u-{numbers.replace('>', '-gt-')}.jpg"
    dl.fetch(site.url(name), og_tmp / "weibo" / "x" / name)
    assert (og_tmp / "weibo" / "x" / name).exists()


def test_free_space_of_a_folder_that_does_not_exist_yet(og_tmp, disk):
    disk(free=3 * GB)
    assert TS.free_space(og_tmp / "not" / "there" / "yet") == (3 * GB, 100 * GB)
    assert TS.gb_text(1.2 * GB) == "1.2 GB" and TS.gb_text(2 * GB) == "2 GB" and TS.gb_text(0.1 * GB) == "0.1 GB"
    assert TS.gb_text(37 * MB) == "37 MB" and TS.gb_text(-5) == "0 MB"


def test_a_pool_job_that_reports_its_own_failure_reports_a_local_one(site, og_tmp, full_disk):
    """Engines' own pool jobs (common.dash_job, the 小红书 jobs) report ``em.file("fail", …)`` themselves: the
    DiskFullError text they report is a local failure too (``Emitter.file``)."""
    full_disk(after=0)
    folder = og_tmp / "weibo" / "someone"
    em = Emitter(io.StringIO())
    dl = base.MediaDownloader(_spec(og_tmp), em)

    def job(dl, path):
        try:
            dl.fetch(site.url("job.jpg"), path)
            dl.em.file("ok", str(path))
        except Exception as e:  # noqa: BLE001  (what the engines' jobs do)
            dl.em.file("fail", str(path), f"{type(e).__name__}: {e}")

    dl.submit(job, dl, folder / "j1.jpg")
    with pytest.raises(DiskFullError):
        dl.wait()
    assert em.fail == 1 and em.local_fail == 1 and em.failed == []
    # a merge that ran out of space (ffmpeg's text) is local as well, and stops the task on its own
    em2 = Emitter(io.StringIO())
    em2.file("fail", str(folder / "m.mp4"), "RuntimeError: ffmpeg 合并失败: av_interleaved_write_frame(): "
                                            "No space left on device")
    assert em2.local_fail == 1 and em2.failed == [] and isinstance(em2.local_error, LocalError)
    # a network error text alone is an ordinary failure while nothing stopped the task
    em3 = Emitter(io.StringIO())
    em3.file("fail", str(folder / "n.jpg"), "ConnectionError: Failed to resolve 'cdn.example' (getaddrinfo failed)")
    assert em3.local_fail == 0 and em3.failed == [str(folder / "n.jpg")]


# ====================================================================== the real worker (critic: marker path)
class _Listing:
    """A 微博-style profile listing: one post per file through the real MediaDownloader, ``make_streak`` /
    ``finish_listing``; ``catch``: the listing runs inside ``except LISTING_ERRORS`` -> ``listing_interrupted``;
    ``raise_at``: the listing itself raises DiskFullError at that post (an engine that writes its own files)."""

    def __init__(self, site, folder: Path, n: int = 6, catch: bool = False, raise_at=None, finish_first=False):
        self.site, self.folder, self.n, self.catch, self.raise_at = site, folder, n, catch, raise_at
        self.finish_first = finish_first        # the listing is settled before the downloads end (many engines)

    def run(self, spec, em):
        self.folder.mkdir(parents=True, exist_ok=True)
        streak = common.make_streak(spec, em, self.folder)
        dl = base.MediaDownloader(spec, em)
        posts = 0
        try:
            for i in range(self.n):
                if self.raise_at is not None and i == self.raise_at:
                    raise DiskFullError(DISK_MSG)
                existed = dl.add(self.site.url(f"p{i}.jpg"), self.folder / f"2024010{i}_P{i}x_1.jpg")
                posts += 1
                if streak.update(1, int(existed)):
                    break
            if self.finish_first:
                common.finish_listing(em, self.folder, complete=True)
            dl.wait()
            if not self.finish_first:
                common.finish_listing(em, self.folder, complete=True)
        except common.LISTING_ERRORS as e:
            if not self.catch:
                raise
            common.listing_interrupted(em, self.folder, e, posts, "某人的微博列表")
        finally:
            dl.pool.shutdown(wait=True)


def _run_worker(monkeypatch, engine, spec) -> tuple[list[dict], Emitter]:
    import cozone.engines as eng

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    monkeypatch.setattr(eng, "get_engine", lambda p: engine)
    buf = io.StringIO()
    em = worker.run_worker(spec, Emitter(buf))
    return _events(buf), em


@pytest.mark.parametrize("catch", [False, True], ids=["plain", "except-LISTING_ERRORS"])
@pytest.mark.parametrize("where", ["downloader", "listing"])
def test_a_full_disk_half_way_marks_the_folder_for_one_full_scan_and_is_no_failure(site, og_tmp, monkeypatch,
                                                                                  full_disk, catch, where):
    folder = og_tmp / "weibo" / "someone"
    spec = _spec(og_tmp, stop_on_existing=3)
    for rnd in range(2):                                      # twice: never a round, never failed / gaveup
        full_disk(after=2 if where == "downloader" else None)
        for p in folder.glob("*.jpg"):
            p.unlink()
        engine = _Listing(site, folder, catch=catch, raise_at=2 if where == "listing" else None)
        evs, em = _run_worker(monkeypatch, engine, spec)
        errs = [e for e in evs if e["t"] == "error"]
        assert len(errs) == 1 and (errs[0]["kind"], errs[0]["local"]) == ("local", "disk"), errs
        assert kind_from_event(errs[0]) == ErrorKind.LOCAL
        assert not any("获取中断" in str(e.get("msg")) for e in evs), "no listing gap of the platform"
        assert em.ok == 2 and em.failed == []
        st = common.IncompleteMarker(folder).read()
        assert st["kind"] == common.INTERRUPTED and st["reason"] == common.LOCAL_CUT_REASON, (rnd, st)
        assert st["failed"] == [] and int(st.get("rounds") or 0) == 0
        assert common.is_outside_cut(st["reason"])
        assert evs[-1]["t"] == "done" and evs[-1]["incomplete"] is True
        assert common.make_streak(spec, Emitter(io.StringIO()), folder).limit == 0, "the next run scans everything"
    # room again: the full scan completes and the marker goes
    full_disk(None)
    evs, em = _run_worker(monkeypatch, _Listing(site, folder, catch=catch), spec)
    assert [e for e in evs if e["t"] == "error"] == [] and not common.IncompleteMarker(folder).exists()


@pytest.mark.parametrize("finish_first", [False, True])
def test_a_folder_whose_files_failed_locally_keeps_the_marker_it_had(site, og_tmp, monkeypatch, full_disk,
                                                                     finish_first):
    """Nothing new saved (every file of a forced full scan hit the full disk): settle_listings does not see local
    failures and would clear the marker of the earlier run when the listing was complete -- the worker writes it
    again."""
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    assert common.mark_cut_short(folder)                      # an earlier run was cut short
    full_disk(after=0)
    evs, em = _run_worker(monkeypatch, _Listing(site, folder, finish_first=finish_first),
                          _spec(og_tmp, stop_on_existing=3))
    assert em.ok == 0 and em.local_fail >= 1 and em.failed == []
    assert [e["kind"] for e in evs if e["t"] == "error"] == ["local"]
    assert common.IncompleteMarker(folder).forces_full_scan()


def test_an_engine_that_swallows_the_stop_still_ends_local(site, og_tmp, monkeypatch, full_disk):
    folder = og_tmp / "weibo" / "someone"
    full_disk(after=1)

    class Swallow(_Listing):
        def run(self, spec, em):
            try:
                super().run(spec, em)
            except Exception:  # noqa: BLE001
                em.warn("ignored")

    evs, em = _run_worker(monkeypatch, Swallow(site, folder), _spec(og_tmp, stop_on_existing=3))
    errs = [e for e in evs if e["t"] == "error"]
    assert len(errs) == 1 and errs[0]["kind"] == "local" and errs[0]["local"] == "disk"
    assert common.IncompleteMarker(folder).read()["reason"] == common.LOCAL_CUT_REASON


def test_a_single_work_task_gets_no_marker(site, og_tmp, monkeypatch, full_disk):
    folder = og_tmp / "weibo" / "someone"
    full_disk(after=1)
    spec = TaskSpec(url="https://weibo.com/2803301701/AbCdEf", platform="weibo", kind="single", out_dir=str(og_tmp),
                    options=TaskOptions(file_workers=1, chunks=1, timeout=5, sleep=0))
    evs, em = _run_worker(monkeypatch, _Listing(site, folder, n=3), spec)
    assert [e["kind"] for e in evs if e["t"] == "error"] == ["local"]
    assert not common.IncompleteMarker(folder).exists()


# ====================================================================== real gallery-dl (e4)
from tests import test_incremental_tiktok as TIT  # noqa: E402
from tests.test_incremental_tiktok import run as tt_run  # noqa: E402


@pytest.fixture
def tt_site(monkeypatch):
    """The fake tiktok.com of test_incremental_tiktok (its ``site`` fixture, under another name here)."""
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor import tiktok as gtt

    s = TIT.FakeTikTok()
    monkeypatch.setattr(gcommon.Extractor, "request", lambda self, url, *a, **kw: s.request(self, url, *a, **kw))
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_cache", {})
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_app_context_cache", {})
    return s


class _FakeResp:
    status_code = 200
    headers = {"Content-Length": "1000"}

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size=1):
        yield b"v" * 1000

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class _FakeSession:
    """The native downloader's session: no network, every GET answers 1000 bytes."""

    def __init__(self):
        import requests

        self.cookies = requests.cookies.RequestsCookieJar()
        self.headers: dict = {}
        self.calls: Counter = Counter()

    def get(self, url, **kw):
        self.calls[url] += 1
        return _FakeResp()

    def head(self, url, **kw):
        return _FakeResp()


def test_a_full_disk_on_tiktok_is_disk_full_never_a_region_restriction(tt_site, og_tmp, monkeypatch, full_disk):
    from cozone.engines import gdl_runner as GDL

    sess = _FakeSession()
    monkeypatch.setattr(GDL, "make_session", lambda spec: sess)
    full_disk(after=0)
    with pytest.raises(DiskFullError) as ei:
        tt_run(og_tmp, incremental=0, dry_run=False)
    e = ei.value
    assert "磁盘空间不足" in str(e) and "地区限制" not in str(e) and "Cookie" not in str(e)
    assert full_disk.sleeps == [] and max(sess.calls.values()) == 1
    assert sum(sess.calls.values()) <= 2, "file_workers 2: the listing stops at the next file"
    ev = worker.refined_event(worker.error_event_for(e), e)
    assert (ev["kind"], ev["local"]) == ("local", "disk")


def test_ytdlp_says_the_disk_is_full(og_tmp):
    from cozone.engines.ytdl_runner import YtdlRunner

    buf = io.StringIO()
    em = Emitter(buf)
    yr = YtdlRunner(_spec(og_tmp, file_workers=1), em, str(og_tmp / "bilibili" / "x" / "%(id)s.%(ext)s"))

    def extract(url, download=True):
        yr._announce({"id": "BV1xx", "title": "t"})
        yr.ydl.params["logger"].error("ERROR: unable to write data: [Errno 28] No space left on device")

    yr.ydl.extract_info = extract
    with pytest.raises(DiskFullError) as ei:
        yr.download("https://www.bilibili.com/video/BV1xx")
    assert "磁盘空间不足" in str(ei.value) and yr.fail == 1
    fails = [e for e in _events(buf) if e.get("t") == "file"]
    assert len(fails) == 1 and fails[0]["local"] is True and em.failed == []
    with pytest.raises(DiskFullError):
        yr.download("https://www.bilibili.com/video/BV2yy")          # the task was stopped: at once
    yr.close()


# ====================================================================== the scheduler's disk gate
class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def bare(monkeypatch, fresh_appdata):
    """A Scheduler without its loop thread: ``_tick`` / ``_finish`` are driven by hand, ``_run`` only records."""
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    sched = S.Scheduler(lambda: (8, {"weibo": 8}), lambda st: None, auto_retry=lambda: 2)
    sched.clock = Clock(1_800_000_000.0)
    sched.locals, sched.notices, sched.updates = [], [], []
    sched.on_local = lambda what, text: sched.locals.append((what, text))
    sched.on_notice = lambda title, text: sched.notices.append(text)
    sched.check_updates = lambda: True
    sched.apply_updates = lambda: sched.updates.append(1) or {}
    sched.last_update_time = lambda: 0.0
    sched._probes.ttl = 0.0                       # every pass looks again (the cache has its own test)
    sched.started = started
    yield sched
    sched.shutdown()


def _add(sched, og_tmp, i: int = 0) -> S.TaskState:
    return sched.add(TaskSpec(url=f"https://weibo.com/u/{1000 + i}", platform="weibo", kind="profile",
                              out_dir=str(og_tmp / "dl")))


def _running(sched, og_tmp, i: int = 0, ok: int = 0) -> S.TaskState:
    st = _add(sched, og_tmp, i)
    st.status, st.ok = S.RUNNING, ok
    return st


def _tick_started(sched, n: int) -> bool:
    sched._tick()
    return _wait(lambda: len(sched.started) >= n, 5)


def test_a_full_disk_parks_the_task_without_a_retry_and_space_lets_it_go_on(bare, og_tmp, disk):
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=0.1 * GB)
    tasks = [_running(sched, og_tmp, i, ok=2 * i) for i in range(3)]
    for st in tasks:
        sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    for st in tasks:
        assert (st.status, st.retries, st.error_kind, st.local_wait) == (S.QUEUED, 0, "local", "disk")
        assert st.message == "等待磁盘空间：剩余 0.1 GB（保留 2 GB）"
        assert st.to_dict()["local_wait"] == "disk" and st.unfinished
    assert tasks[1].interrupted and not tasks[0].interrupted, "saved files: the next attempt scans everything"
    assert [w for w, _ in sched.locals] == ["disk"], "announced once"
    assert sched.locals[0][1].startswith("下载时写不进去（剩余 0.1 GB）") and "3 GB" in sched.locals[0][1]
    assert sched.updates == [] and sched.notices == [] and sched._failures == {} and sched.cooldown_until == {}
    assert sched.throttle == {}
    sched._tick()
    time.sleep(0.2)
    assert sched.started == [] and "等待磁盘空间：剩余 0.1 GB（保留 2 GB），3 个任务等待" in sched.gate_text()
    disk(free=2.5 * GB)                                      # above 保留空间, below 保留空间 + 1 GB: still waiting
    sched._tick()
    time.sleep(0.2)
    assert sched.started == []
    disk(free=3.2 * GB)
    assert _tick_started(sched, 3) and sorted(sched.started) == sorted(t.id for t in tasks)
    assert all(t.local_wait == "" for t in tasks) and "等待磁盘空间" not in sched.gate_text()
    assert len(sched.locals) == 1


def test_no_task_starts_below_the_reserve_and_announces_it_once(bare, og_tmp, disk):
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=1.2 * GB)
    st = _add(sched, og_tmp)
    sched._tick()
    sched._tick()
    time.sleep(0.2)
    assert sched.started == [] and st.status == S.QUEUED and st.local_wait == "disk"
    assert st.message == "等待磁盘空间：剩余 1.2 GB（保留 2 GB）" and st.retries == 0
    assert sched.locals == [("disk", "下载目录所在的磁盘只剩 1.2 GB，低于设置的保留空间 2 GB：新的下载暂不开始，"
                                     "腾出空间（剩余 3 GB 以上）后自动继续")]
    sched.get_reserve_gb = lambda: 0.0                      # 0 = no check: the gate opens
    assert _tick_started(sched, 1) and st.local_wait == "" and st.message == ""


@pytest.mark.parametrize("numbers", ["error", "free>total"])
def test_numbers_that_cannot_be_read_never_hold_a_task_back(bare, og_tmp, disk, numbers):
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    if numbers == "error":
        disk(error=True)
    else:
        disk(free=900 * GB, total=100 * GB)
    _add(sched, og_tmp)
    assert _tick_started(sched, 1) and sched.locals == []


def test_three_full_disks_at_the_very_start_end_the_task_as_local(bare, og_tmp, disk):
    sched = bare
    disk(free=0.1 * GB)
    st = _running(sched, og_tmp)
    for i in range(2):
        st.status, st.ok = S.RUNNING, 0
        sched._finish(st, [DISK_MSG], False)                 # no kind: the text says a full disk
        assert st.status == S.QUEUED and st.disk_strikes == i + 1 and st.retries == 0
    st.status, st.ok = S.RUNNING, 3                          # it saved files: no strike, the count starts again
    sched._finish(st, [DISK_MSG], False)
    assert st.status == S.QUEUED and st.disk_strikes == 0
    for _ in range(3):
        st.status, st.ok = S.RUNNING, 0
        sched._finish(st, [DISK_MSG], False)
    assert st.status == S.FAILED and st.error_kind == "local" and st.retries == 0
    assert st.message == S.DISK_FAILED.format(n=3) and st.message.startswith("磁盘空间不足")
    assert sched.updates == [] and sched.notices == [] and sched._failures == {}
    assert len(sched.locals) == 1 and st.local_wait == ""
    sched.retry(st.id)                                       # 重试 by hand: the count starts again
    assert st.disk_strikes == 0 and st.status == S.QUEUED


def test_a_drive_whose_numbers_contradict_the_failure_is_tried_again_hourly(bare, og_tmp, disk):
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=50 * GB)                                       # plenty, says the drive -- the write failed anyway
    st = _running(sched, og_tmp)
    sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    at = time.strftime("%H:%M", time.localtime(sched.clock.t + S.DISK_RETRY))
    assert st.message == f"等待磁盘空间：写入时磁盘已满，{at} 再试一次（也可右键任务「仍然继续」）"
    assert sched.locals == [("disk", S.DISK_BLIND_NOTICE)]
    sched._tick()
    time.sleep(0.2)
    assert sched.started == []
    sched.clock.t += S.DISK_RETRY + 1
    assert _tick_started(sched, 1)
    # the retry fails again: waiting again, not announced again
    st.status = S.RUNNING
    sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert st.status == S.QUEUED and st.local_wait == "disk" and len(sched.locals) == 1
    # space really grew by 1 GB beyond what the failure saw: no need to wait for the hour
    disk(free=51.5 * GB)
    assert _tick_started(sched, 2)


def test_a_file_the_reserve_refused_is_not_called_a_full_disk(bare, og_tmp, disk):
    """(review) The downloader's 保留空间 check refused the next file (3.5 GB free, a 1.6 GB video, 2 GB to keep):
    nothing was written and the drive's numbers are right.  The task waits like a drive whose numbers contradict a
    failure (1 GB more room than now, or an hour later), but nothing says the disk filled up or reports wrong
    numbers (it used to say both)."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=3.5 * GB)
    dl = base.MediaDownloader(_spec(og_tmp, min_free_mb=2048), Emitter(io.StringIO()))
    with pytest.raises(DiskFullError) as ei:
        dl._check_room(int(1.6 * GB))
    msg = str(ei.value)
    assert msg == f"磁盘空间不足：剩余 3.5 GB，这个文件需要 1.6 GB，下载后会{TS.RESERVE_TAG} 2 GB"
    st = _running(sched, og_tmp)
    sched._finish(st, [msg], False, kind=ErrorKind.LOCAL, local="disk")
    at = time.strftime("%H:%M", time.localtime(sched.clock.t + S.DISK_RETRY))
    assert (st.status, st.local_wait, st.retries) == (S.QUEUED, "disk", 0)
    assert st.message == f"等待磁盘空间：剩余 3.5 GB，下一个文件放不下（保留 2 GB），{at} 再试一次"
    assert sched.locals == [("disk", S.DISK_BIG_NOTICE.format(free="3.5 GB", reserve="2 GB"))]
    assert "不准确" not in sched.locals[0][1] and "已满" not in st.message
    sched._tick()
    time.sleep(0.2)
    assert sched.started == [] and st.message in sched.gate_text()
    disk(free=4.6 * GB)                                      # 1 GB more than when it stopped: it goes on
    assert _tick_started(sched, 1) and len(sched.locals) == 1
    # a real full disk with the same numbers is still the drive whose numbers cannot be trusted
    st.status = S.RUNNING
    disk(free=50 * GB)
    sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert "写入时磁盘已满" in st.message


def test_go_on_lifts_the_wait_and_the_reserve_check(bare, og_tmp, disk):
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=1.2 * GB)
    st = _add(sched, og_tmp)
    sched._tick()
    time.sleep(0.2)
    assert sched.started == [] and st.local_wait == "disk"
    assert sched.go_on_disk() == 1 and st.local_wait == "" and st.message == ""
    assert _tick_started(sched, 1), "「仍然继续」: starts although the drive is below 保留空间"
    assert TS.root_key(st.spec.out_dir) in sched._disk_go
    # the disk is really full now: waiting again (and announced again), the check is back
    st.status = S.RUNNING
    sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert st.local_wait == "disk" and not sched._disk_go and len(sched.locals) == 2


def test_go_on_for_a_file_too_big_for_the_reserve_is_not_undone_at_once(bare, og_tmp, disk):
    """(integration, test_v012_e2e_local L4) 「仍然继续」 on the notice of a file the 保留空间 check refused: 3.5 GB
    free is already 保留空间 + 1 GB, so "the space came back" must mean more than the hold saw -- it used to end the
    override before the task started, and the file was refused again."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=3.5 * GB)
    rk = TS.root_key(str(og_tmp / "dl"))
    st = _running(sched, og_tmp)
    sched._finish(st, [f"磁盘空间不足：剩余 3.5 GB，这个文件需要 1.6 GB，下载后会{TS.RESERVE_TAG} 2 GB"], False,
                  kind=ErrorKind.LOCAL, local="disk")
    assert st.local_wait == "disk" and sched._disk_holds[rk]["big"]
    assert sched.go_on_disk() == 1 and _tick_started(sched, 1)
    assert rk in sched._disk_go, "still lifted when it started: the worker gets no 保留空间 check"
    _add(sched, og_tmp, 1)                                   # (the drive is looked at for a queued task)
    assert _tick_started(sched, 2) and rk in sched._disk_go
    _add(sched, og_tmp, 2)
    disk(free=4.6 * GB)                                      # 1 GB more than the refusal saw: the override ends
    sched._tick()
    assert rk not in sched._disk_go and rk not in sched._disk_go_free


def test_a_file_too_big_for_the_reserve_three_times_says_so_when_it_stops(bare, og_tmp, disk):
    """(integration) The hourly retries of a file the 保留空间 check refused count as full disks before anything was
    saved; the third stops the task -- with a text that says the file does not fit, not that nothing could be
    written."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=3.5 * GB)
    refused = f"磁盘空间不足：剩余 3.5 GB，这个文件需要 1.6 GB，下载后会{TS.RESERVE_TAG} 2 GB"
    st = _running(sched, og_tmp)
    for _ in range(3):
        st.status, st.ok = S.RUNNING, 0
        sched._finish(st, [refused], False, kind=ErrorKind.LOCAL, local="disk")
    assert (st.status, st.error_kind) == (S.FAILED, "local")
    assert st.message == S.DISK_BIG_FAILED.format(n=3) and "放不下" in st.message and "写不进去" not in st.message
    assert sched.updates == [] and sched._failures == {} and len(sched.locals) == 1


def test_the_end_of_a_disk_problem_is_told_once(bare, og_tmp, disk):
    """(integration) ``on_local_over``: space back -> ("disk", "back") once, also when the hourly retry of a full disk
    worked; never while the problem goes on, and never after 「仍然继续」 (the GUI handles that notice itself)."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    sched.get_reserve_gb = lambda: 2.0
    disk(free=0.1 * GB)
    st = _running(sched, og_tmp)
    sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    sched._tick()
    assert len(sched.locals) == 1 and overs == []
    disk(free=3.2 * GB)
    assert _tick_started(sched, 1) and overs == [("disk", "back")]
    sched._tick()
    assert overs == [("disk", "back")], "once"
    # numbers that contradict the failure: the hourly retry is no end of the problem, the retry that worked is
    disk(free=50 * GB)
    st.status = S.RUNNING
    sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert len(sched.locals) == 2
    sched.clock.t += S.DISK_RETRY + 1
    assert _tick_started(sched, 2) and overs == [("disk", "back")]
    st.status, st.ok = S.RUNNING, 3
    sched._finish(st, [], False)
    assert st.status == S.DONE and overs == [("disk", "back")] * 2
    # 「仍然继续」: no "back" afterwards
    disk(free=1.2 * GB)
    st2 = _add(sched, og_tmp, 1)
    sched._tick()
    assert st2.local_wait == "disk" and len(sched.locals) == 3
    assert sched.go_on_disk() == 1 and _tick_started(sched, 3)
    disk(free=9 * GB)
    _add(sched, og_tmp, 2)
    sched._tick()
    assert overs == [("disk", "back")] * 2


def test_a_task_done_while_another_waits_for_space_ends_nothing(bare, og_tmp, disk):
    """A task of the drive that completes (its files were written before the disk filled up) drops the announcement,
    but the other one still waits at the gate: the problem is not over until the gate opens."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    sched.get_reserve_gb = lambda: 2.0
    disk(free=0.1 * GB)
    a = _running(sched, og_tmp, 0)
    b = _running(sched, og_tmp, 1, ok=2)
    sched._finish(a, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    sched._finish(b, [], False)
    assert b.status == S.DONE and a.local_wait == "disk" and overs == []
    disk(free=3.2 * GB)
    assert _tick_started(sched, 1) and overs == [("disk", "back")]


def test_a_task_done_meanwhile_never_ends_a_shortage_it_did_not_wait_for(bare, og_tmp, disk):
    """(final review lifecycle-3) The DONE of a task that never waited for space - another subscription with nothing
    new, running while the hourly retry had lifted the hold - ends nothing: the retried task that fails again is the
    same shortage (no second announcement, no 「磁盘空间够了」 in between), hour after hour."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    sched.get_reserve_gb = lambda: 2.0
    disk(free=50 * GB)                                       # the drive's numbers contradict the failure
    x = _running(sched, og_tmp, 0)
    sched._finish(x, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    for hour in range(3):
        sched.clock.t += S.DISK_RETRY + 1
        y = _running(sched, og_tmp, 10 + hour)
        assert _tick_started(sched, hour + 1) and x.status == S.RUNNING, "the hourly retry"
        y.skip = 12
        sched._finish(y, [], False)
        assert y.status == S.DONE and overs == []
        x.ok = 1                                             # (it saved a file each time: no strike)
        sched._finish(x, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
        assert x.local_wait == "disk" and len(sched.locals) == 1 and overs == [], hour
    # its own DONE (the retry worked) ends it
    sched.clock.t += S.DISK_RETRY + 1
    assert _tick_started(sched, 4)
    x.ok = 2
    sched._finish(x, [], False)
    assert x.status == S.DONE and overs == [("disk", "back")]


def test_a_task_done_below_the_reserve_then_a_refused_write_is_one_shortage(bare, og_tmp, disk):
    """(final review lifecycle-3) Below 保留空间 a task that was running anyway completes, then another running task
    hits the full disk: one shortage, told once (the DONE used to drop the announcement in between)."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    sched.get_reserve_gb = lambda: 2.0
    disk(free=1.2 * GB)
    a, b = _running(sched, og_tmp, 0), _running(sched, og_tmp, 1)
    q = _add(sched, og_tmp, 2)
    sched._tick()
    assert q.local_wait == "disk" and len(sched.locals) == 1
    a.ok = 3
    sched._finish(a, [], False)
    assert a.status == S.DONE and overs == []
    sched._finish(b, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert b.local_wait == "disk" and len(sched.locals) == 1 and overs == []


def test_a_file_too_big_for_the_reserve_holds_only_its_own_task(bare, og_tmp, disk):
    """(final review lifecycle-5) 3.5 GB free, 保留空间 2 GB, one 1.6 GB video: only that task waits (hourly, or for
    1 GB more room); every other task of the drive starts at once - its files are checked against 保留空间 anyway.
    After its third refusal it stops, and no hold outlives it."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=3.5 * GB)
    refused = f"磁盘空间不足：剩余 3.5 GB，这个文件需要 1.6 GB，下载后会{TS.RESERVE_TAG} 2 GB"
    x = _running(sched, og_tmp, 0)
    sched._finish(x, [refused], False, kind=ErrorKind.LOCAL, local="disk")
    assert x.local_wait == "disk" and "下一个文件放不下" in x.message
    y = _add(sched, og_tmp, 1)                               # a small-file subscription 10 minutes later
    assert _tick_started(sched, 1) and sched.started == [y.id] and (y.local_wait, y.message) == ("", "")
    assert x.status == S.QUEUED and x.local_wait == "disk" and f"{x.message}，1 个任务等待" in sched.gate_text()
    for n in (2, 3):                                         # its hourly retries: refused again
        sched.clock.t += S.DISK_RETRY + 1
        assert _tick_started(sched, n) and sched.started[-1] == x.id
        sched._finish(x, [refused], False, kind=ErrorKind.LOCAL, local="disk")
    assert x.status == S.FAILED and x.message == S.DISK_BIG_FAILED.format(n=3)
    assert sched._disk_holds == {}, "no hold outlives the task the file was too big for"
    z = _add(sched, og_tmp, 2)
    assert _tick_started(sched, 4) and sched.started[-1] == z.id and z.local_wait == ""
    assert len(sched.locals) == 1 and sched.updates == [] and sched._failures == {}


def test_a_lowered_reserve_ends_the_wait_and_the_text_names_its_threshold(bare, og_tmp, disk):
    """(final review lifecycle-6) A task waiting below 保留空间 2 GB: with 2.5 GB free it still waits for 3 GB, and its
    text says so (it used to read 「剩余 2.5 GB（保留 2 GB）」 while waiting); 保留空间 lowered below the free space
    is the user's call: the wait ends."""
    sched = bare
    reserve = {"gb": 2.0}
    sched.get_reserve_gb = lambda: reserve["gb"]
    disk(free=1.5 * GB)
    st = _add(sched, og_tmp)
    sched._tick()
    assert st.message == "等待磁盘空间：剩余 1.5 GB（保留 2 GB）"
    disk(free=2.5 * GB)
    sched._tick()
    assert st.local_wait == "disk" and st.message == "等待磁盘空间：剩余 2.5 GB，空出到 3 GB 以上后继续（保留 2 GB）"
    assert f"{st.message}，1 个任务等待" in sched.gate_text() and sched.started == []
    disk(free=1.5 * GB)
    reserve["gb"] = 1.0
    assert _tick_started(sched, 1) and st.local_wait == "" and st.message == ""


def _refused(free_gb: float, need_gb: float, reserve_gb: float = 2.0) -> str:
    """What the downloader's 保留空间 check says (base.MediaDownloader._check_room)."""
    return (f"磁盘空间不足：剩余 {TS.gb_text(free_gb * GB)}，这个文件需要 {TS.gb_text(need_gb * GB)}，下载后会"
            f"{TS.RESERVE_TAG} {TS.gb_text(reserve_gb * GB)}")


def test_a_file_refused_with_the_reserve_still_free_waits_alone_never_as_a_full_disk(bare, og_tmp, disk):
    """(final review scheduler-2 / ui-4) Every file under 1 GB is refused with less than 保留空间 + 1 GB free: such a
    refusal held the whole drive as 「下载时写不进去」 and waited for 保留空间 + 1 GB.  With 保留空间 still free only
    that task waits (「下一个文件放不下」), the other tasks of the drive go on; below 保留空间 the whole drive waits for
    保留空间 (its own text), never 「写不进去」 - also right after 保留空间 was lowered.  (regr2 scheduler-1: a refusal
    with less than 保留空间 + 1 GB free is told to wait for 保留空间 + 1 GB; the drive-wide wait below 保留空间 that
    follows is the same wait - not told a second time.)"""
    sched = bare
    reserve = {"gb": 2.0}
    sched.get_reserve_gb = lambda: reserve["gb"]
    rk = TS.root_key(str(og_tmp / "dl"))
    disk(free=2.5 * GB)
    a = _running(sched, og_tmp, 0)
    sched._finish(a, [_refused(2.5, 0.8)], False, kind=ErrorKind.LOCAL, local="disk")
    assert a.local_wait == "disk" and "下一个文件放不下" in a.message and sched._disk_holds[rk]["big"]
    assert sched.locals == [("disk", S.DISK_BAND_NOTICE.format(free="2.5 GB", reserve="2 GB", need="3 GB"))]
    b = _add(sched, og_tmp, 1)                                # a small-file subscription a minute later
    assert _tick_started(sched, 1) and sched.started == [b.id] and b.local_wait == ""
    # another task refused below 保留空间: now the whole drive waits for it, with the 保留空间 text
    disk(free=1.5 * GB)
    c = _running(sched, og_tmp, 2)
    sched._finish(c, [_refused(1.5, 0.2)], False, kind=ErrorKind.LOCAL, local="disk")
    h = sched._disk_holds[rk]
    assert not h["full"] and not h.get("big") and c.local_wait == "disk"
    assert c.message == "等待磁盘空间：剩余 1.5 GB（保留 2 GB）" and len(sched.locals) == 1
    d = _add(sched, og_tmp, 3)
    sched._tick()
    assert d.local_wait == "disk" and a.local_wait == "disk"
    assert not any("写不进去" in t for _, t in sched.locals)
    # 保留空间 lowered below the free space: the wait ends; the next 0.8 GB file that does not fit waits alone
    reserve["gb"] = 1.0
    assert _tick_started(sched, 4) and d.local_wait == "" and c.local_wait == ""
    n = len(sched.locals)
    d.status = S.RUNNING
    sched._finish(d, [_refused(1.5, 0.8, 1.0)], False, kind=ErrorKind.LOCAL, local="disk")
    assert sched._disk_holds[rk]["big"] and d.local_wait == "disk" and "下一个文件放不下" in d.message
    assert sched.locals[n:] == [("disk", S.DISK_BAND_NOTICE.format(free="1.5 GB", reserve="1 GB", need="2 GB"))]
    e = _add(sched, og_tmp, 4)
    assert _tick_started(sched, 5) and sched.started[-1] == e.id and e.local_wait == ""
    assert not any("写不进去" in t for _, t in sched.locals) and sched.updates == [] and sched._failures == {}


def test_a_big_file_hold_that_turns_into_a_reserve_hold_is_told_again(bare, og_tmp, disk):
    """(final review scheduler-5) A file too big for 保留空间 holds only its task; when the drive then drops below
    保留空间 the whole drive waits - that is announced (the 保留空间 text), the notice no longer says one file does not
    fit and that it is tried hourly."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    rk = TS.root_key(str(og_tmp / "dl"))
    disk(free=3.5 * GB)
    x = _running(sched, og_tmp, 0)
    sched._finish(x, [_refused(3.5, 1.6)], False, kind=ErrorKind.LOCAL, local="disk")
    assert sched.locals == [("disk", S.DISK_BIG_NOTICE.format(free="3.5 GB", reserve="2 GB"))]
    disk(free=1.5 * GB)                                       # another program filled the drive meanwhile
    y = _add(sched, og_tmp, 1)
    sched._tick()
    h = sched._disk_holds[rk]
    assert not h["full"] and not h.get("big") and y.local_wait == "disk" and x.local_wait == "disk"
    assert sched.locals[1:] == [("disk", S.DISK_LOW_NOTICE.format(free="1.5 GB", reserve="2 GB", need="3 GB"))]
    sched._tick()
    assert len(sched.locals) == 2, "once"


def test_a_shortage_ends_when_files_are_written_again_not_when_the_waiting_task_leaves(bare, og_tmp, disk):
    """(final review scheduler-3) A drive whose numbers contradict the failure: the hourly retry starts the waiting
    task and the ones held meanwhile; the user pauses the waiting one, the others write files.  That DONE ends the
    shortage ('back'; it used to need the waiting task's own DONE, so the notice and its 「仍然继续」 stayed until the
    drive's queue was empty, and a real full disk meanwhile was never told).  A DONE with nothing new ends nothing."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    sched.get_reserve_gb = lambda: 2.0
    disk(free=50 * GB)
    x = _running(sched, og_tmp, 0)
    sched._finish(x, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    ys = [_add(sched, og_tmp, 1 + i) for i in range(3)]
    sched._tick()
    assert all(y.local_wait == "disk" for y in ys)
    sched.clock.t += S.DISK_RETRY + 1
    assert _tick_started(sched, 4)
    assert sched.pause(x.id)
    sched._finish(x, [], False)
    assert x.status == S.PAUSED
    ys[0].skip = 9                                            # nothing new: proves nothing
    sched._finish(ys[0], [], False)
    assert ys[0].status == S.DONE and overs == []
    sched._tick()
    assert overs == [] and len(sched.locals) == 1, "(the others held meanwhile still run: it goes on)"
    ys[1].ok = 5                                              # files written again
    sched._finish(ys[1], [], False)
    assert ys[1].status == S.DONE and overs == [("disk", "back")]
    disk(free=0.1 * GB)                                       # later the disk really fills up: a new shortage, told
    sched._finish(ys[2], [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert ys[2].local_wait == "disk" and len(sched.locals) == 2


def test_a_shortage_nobody_waits_for_any_more_is_over_while_other_tasks_run(bare, og_tmp, disk):
    """(final review scheduler-3) The hourly retry, the retried task fails again while another one finishes with
    nothing new: one shortage (no 'back', no second balloon).  Then the waiting task is paused while a task that never
    waited runs: nobody waits any more - over ('idle'), so that task's real full disk is told (the announcement used
    to stay as long as any task of the drive was queued or running)."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    sched.get_reserve_gb = lambda: 2.0
    disk(free=50 * GB)
    z = _running(sched, og_tmp, 0)
    sched._finish(z, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    q = _add(sched, og_tmp, 1)
    sched._tick()
    assert q.local_wait == "disk"
    sched.clock.t += S.DISK_RETRY + 1
    assert _tick_started(sched, 2)
    q.skip = 4
    sched._finish(q, [], False)
    z.ok = 1                                                  # (it saved a file: no strike)
    sched._finish(z, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    sched._tick()
    assert z.local_wait == "disk" and len(sched.locals) == 1 and overs == [], "the same shortage"
    sched.clock.t += S.DISK_RETRY + 1
    r = _add(sched, og_tmp, 2)                                # queued as the hourly retry opens: never waits
    assert _tick_started(sched, 4) and r.status == S.RUNNING and r.local_wait == ""
    assert sched.pause(z.id)
    sched._finish(z, [], False)
    sched._tick()
    assert overs == [("disk", "idle")] and not sched._announced
    disk(free=0.1 * GB)
    sched._finish(r, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert r.local_wait == "disk" and len(sched.locals) == 2, "the real full disk is told"


def test_tasks_that_waited_for_an_earlier_shortage_keep_no_later_notice(bare, og_tmp, disk):
    """The tasks held below 保留空间 start once the space is back: that shortage is over for them too - a file too big
    for 保留空间 later, which stops after its third refusal, leaves no notice behind while they still run."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    sched.get_reserve_gb = lambda: 2.0
    disk(free=1.5 * GB)
    a, b = _add(sched, og_tmp, 0), _add(sched, og_tmp, 1)
    sched._tick()
    assert a.local_wait == b.local_wait == "disk"
    disk(free=3.5 * GB)
    assert _tick_started(sched, 2) and overs == [("disk", "back")]
    c = _running(sched, og_tmp, 2)
    for _ in range(3):
        c.status, c.ok = S.RUNNING, 0
        sched._finish(c, [_refused(3.5, 1.6)], False, kind=ErrorKind.LOCAL, local="disk")
    assert c.status == S.FAILED and a.status == b.status == S.RUNNING
    assert not sched._announced and overs == [("disk", "back"), ("disk", "idle")]


def test_a_file_refused_just_above_the_reserve_waits_for_room_never_hourly(bare, og_tmp, disk):
    """(final review regr2 scheduler-1) A drive filling up with videos settles between 保留空间 and 保留空间 + 1 GB:
    every file under 1 GB is refused there.  Such a refusal was retried hourly and counted as a strike - the video
    tasks restarted every hour (a whole-profile listing, a full scan after saved files) and ended FAILED within two
    hours, the notice went ('idle') and freed space resumed nothing.  It waits for 保留空间 + 1 GB like the gate: no
    hourly retry, no strike; the other tasks of the drive still start (their files are checked anyway)."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    sched.get_reserve_gb = lambda: 2.0
    rk = TS.root_key(str(og_tmp / "dl"))
    disk(free=2.4 * GB)
    tasks = [_running(sched, og_tmp, i, ok=3 if i == 0 else 0) for i in range(4)]     # (the first saved files first)
    for st in tasks:
        sched._finish(st, [_refused(2.4, 0.5)], False, kind=ErrorKind.LOCAL, local="disk")
    h = sched._disk_holds[rk]
    assert h["big"] and not h["blind"] and sorted(h["tasks"]) == sorted(t.id for t in tasks)
    assert [(t.status, t.local_wait, t.disk_strikes, t.retries) for t in tasks] == [(S.QUEUED, "disk", 0, 0)] * 4
    assert tasks[0].message == "等待磁盘空间：剩余 2.4 GB，下一个文件放不下，空出到 3 GB 以上后继续（保留 2 GB）"
    assert sched.locals == [("disk", S.DISK_BAND_NOTICE.format(free="2.4 GB", reserve="2 GB", need="3 GB"))]
    assert "每小时" not in sched.locals[0][1]
    for hour in range(3):
        sched.clock.t += S.DISK_RETRY + 1
        sched._tick()
        time.sleep(0.2)
        assert sched.started == [], f"hour {hour + 1}: restarted"
    assert all(t.status == S.QUEUED and t.disk_strikes == 0 for t in tasks) and overs == [] and len(sched.locals) == 1
    q = _add(sched, og_tmp, 9)                                # an image subscription of the same drive
    assert _tick_started(sched, 1) and sched.started == [q.id] and q.local_wait == ""
    disk(free=3.2 * GB)                                       # 保留空间 + 1 GB: they go on
    assert _tick_started(sched, 5) and sorted(sched.started[1:]) == sorted(t.id for t in tasks)
    assert overs == [("disk", "back")] and len(sched.locals) == 1


def test_a_refusal_just_above_the_reserve_keeps_the_drives_reserve_wait(bare, og_tmp, disk):
    """(final review regr2 scheduler-2) The whole drive waits below 保留空间 (3 tasks, until 保留空间 + 1 GB); the free
    space climbs to 2.3 GB and a task that ran all along is refused on a 0.5 GB file: the drive's wait holds it as
    well.  It used to be replaced by a hold of that task alone - every waiting task started at 2.3 GB while the notice
    still said to wait for 3 GB, and the next dip below 保留空间 was told a second time."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    rk = TS.root_key(str(og_tmp / "dl"))
    disk(free=1.5 * GB)
    r = _running(sched, og_tmp, 0)
    waiting = [_add(sched, og_tmp, 1 + i) for i in range(3)]
    sched._tick()
    assert all(t.local_wait == "disk" for t in waiting) and len(sched.locals) == 1
    disk(free=2.3 * GB)
    sched._tick()
    sched._finish(r, [_refused(2.3, 0.5)], False, kind=ErrorKind.LOCAL, local="disk")
    h = sched._disk_holds[rk]
    assert not h["full"] and not h.get("big") and r.local_wait == "disk" and r.disk_strikes == 0
    sched._tick()
    time.sleep(0.2)
    assert sched.started == [] and all(t.local_wait == "disk" for t in waiting + [r])
    disk(free=1.9 * GB)
    sched._tick()
    assert len(sched.locals) == 1, "one shortage, told once"
    disk(free=3.2 * GB)
    assert _tick_started(sched, 4) and len(sched.locals) == 1


@pytest.mark.parametrize("hold", ["big", "blind"])
def test_another_tasks_files_during_the_hourly_retry_end_nothing(bare, og_tmp, disk, hold):
    """(final review regr2 scheduler-3 / ui-3) The hourly retry lifts the hold of a file too big for 保留空间 (or of a
    drive whose numbers contradict a full disk) while its task runs again; another task of the drive - never held, or
    held with it and started with it - finishes with new files before the refused one fails again.  That said
    「磁盘空间够了」 ('back') and the same unsolved refusal popped a new balloon every hour.  Only the refused task's
    own success (or a 'space' opening) ends it now."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    sched.get_reserve_gb = lambda: 2.0
    if hold == "big":
        disk(free=10 * GB)
        err = _refused(10, 9.5)
    else:
        disk(free=50 * GB)
        err = DISK_MSG
    x = _running(sched, og_tmp, 0)
    sched._finish(x, [err], False, kind=ErrorKind.LOCAL, local="disk")
    for hour in range(2):
        y = _add(sched, og_tmp, 10 + hour)
        if hold == "big":
            assert _tick_started(sched, len(sched.started) + 1) and y.status == S.RUNNING, "never held"
        else:
            sched._tick()
            assert y.local_wait == "disk", "held with it"
        sched.clock.t += S.DISK_RETRY + 1
        assert _tick_started(sched, len(sched.started) + 1 + (hold == "blind"))
        assert x.status == S.RUNNING and y.status == S.RUNNING, "the hourly retry"
        y.ok = 4
        sched._finish(y, [], False)
        assert y.status == S.DONE and overs == [], hour
        x.ok = 1                                             # (it saved a file each time: no strike)
        sched._finish(x, [err], False, kind=ErrorKind.LOCAL, local="disk")
        sched._tick()
        assert x.local_wait == "disk" and len(sched.locals) == 1 and overs == [], hour
    # its own success ends it
    sched.clock.t += S.DISK_RETRY + 1
    assert _tick_started(sched, len(sched.started) + 1) and x.status == S.RUNNING
    x.ok = 2
    sched._finish(x, [], False)
    assert x.status == S.DONE and overs == [("disk", "back")] and len(sched.locals) == 1


@pytest.mark.parametrize("when", ["in the retry pass", "while it runs"])
def test_a_drive_wide_wait_after_the_hourly_retry_of_a_big_file_is_told(bare, og_tmp, disk, when):
    """(final review regr2 scheduler-5) A file too big for 保留空间 holds its task; the hourly retry lifts that hold and
    the drive drops below 保留空间 - in that very pass, or while the retried task runs and another one is queued.  The
    whole drive waits for 保留空间 + 1 GB then: that is told (DISK_LOW_NOTICE; the notice said one file is tried
    hourly), and in the retry pass nothing starts below 保留空间."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    rk = TS.root_key(str(og_tmp / "dl"))
    disk(free=4 * GB)
    x = _running(sched, og_tmp, 0)
    sched._finish(x, [_refused(4, 3)], False, kind=ErrorKind.LOCAL, local="disk")
    assert sched.locals == [("disk", S.DISK_BIG_NOTICE.format(free="4 GB", reserve="2 GB"))]
    sched.clock.t += S.DISK_RETRY + 1
    if when == "in the retry pass":
        disk(free=1.5 * GB)
        sched._tick()
        time.sleep(0.2)
        assert sched.started == [] and x.local_wait == "disk", "nothing starts below 保留空间"
    else:
        assert _tick_started(sched, 1) and x.status == S.RUNNING
        disk(free=1.5 * GB)
        y = _add(sched, og_tmp, 1)
        sched._tick()
        assert y.local_wait == "disk"
    h = sched._disk_holds[rk]
    assert not h["full"] and not h.get("big")
    assert sched.locals[1:] == [("disk", S.DISK_LOW_NOTICE.format(free="1.5 GB", reserve="2 GB", need="3 GB"))]
    sched._tick()
    assert len(sched.locals) == 2, "once"


def test_a_task_waiting_at_the_old_drive_takes_the_download_folder_set_meanwhile(bare, og_tmp, monkeypatch):
    """(final review lifecycle-2) 下载目录 was changed while a task ran (设置 refreshes the queued tasks only); the task
    then stopped at the old drive - unplugged, or full - and waited there for good.  Now it takes the folder configured
    now within one probe TTL and starts there; the old drive's gate, nobody waiting at it, goes with its notice."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    cfg = {"out": "Q:\\OmniGrab"}
    sched.refresh_spec = lambda spec: setattr(spec, "out_dir", cfg["out"])
    free = {"q": 0.1 * GB, "n": 50 * GB}
    monkeypatch.setattr(shutil, "disk_usage", lambda path: _usage(free.get(str(path)[:1].lower(), 50 * GB)))
    plugged = {"q": False}
    monkeypatch.setattr(S, "root_available", lambda path: plugged.get(str(path)[:1].lower(), True))
    # the drive is gone
    st = sched.add(TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile", out_dir="Q:\\OmniGrab"))
    st.status = S.RUNNING
    cfg["out"] = "N:\\OmniGrab"
    sched._finish(st, ["[WinError 3] 系统找不到指定的路径。: 'Q:\\\\OmniGrab\\\\weibo'"], False)
    assert st.local_wait == "root" and st.spec.out_dir == "Q:\\OmniGrab" and [w for w, _ in sched.locals] == ["root"]
    assert _tick_started(sched, 1) and st.spec.out_dir == "N:\\OmniGrab" and st.local_wait == ""
    assert sched._root_holds == {} and overs == [("root", "idle")]
    # the drive is full ('磁盘空间不足' -> 下载目录 moved to another drive, a task still running fills the old one)
    plugged["q"] = True
    st2 = sched.add(TaskSpec(url="https://weibo.com/u/2", platform="weibo", kind="profile", out_dir="Q:\\OmniGrab"))
    st2.status = S.RUNNING
    sched._finish(st2, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert st2.local_wait == "disk" and sched.locals[-1][0] == "disk"
    assert _tick_started(sched, 2) and st2.spec.out_dir == "N:\\OmniGrab" and st2.local_wait == ""
    assert sched._disk_holds == {} and overs == [("root", "idle"), ("disk", "idle")]


def test_go_on_turns_the_reserve_off_in_the_worker_spec(og_tmp, monkeypatch, fresh_appdata):
    """「仍然继续」 reaches the worker: the copy of the spec it gets has min_free_mb 0 (the stored spec keeps it)."""
    fed: list = []

    class _Proc:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, spec: fed.append(spec))
    monkeypatch.setattr(S, "iter_events", lambda proc: iter([{"t": "done", "ok": 0, "skip": 0, "fail": 0}]))
    sched = S.Scheduler(lambda: (1, {}), lambda st: None)
    try:
        sched.set_paused(True)
        st = sched.add(TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile",
                                out_dir=str(og_tmp / "dl"), options=TaskOptions(min_free_mb=2048)))
        sched._disk_go.add(TS.root_key(st.spec.out_dir))
        st.status = S.RUNNING
        sched._run(st)
        assert fed[-1].options.min_free_mb == 0 and st.spec.options.min_free_mb == 2048
        assert any("仍然继续" in m for _, _, m in st.logs)
        sched._disk_go.clear()
        st.status = S.RUNNING
        sched._run(st)
        assert fed[-1].options.min_free_mb == 2048
    finally:
        sched.shutdown()


def test_disk_and_drive_gates_nobody_waits_at_are_dropped_and_told_again_later(bare, og_tmp, disk, monkeypatch):
    """(integration) Every task waiting for disk space / for the drive was cancelled, deleted or paused: the gate and
    its announcement go, so the next shortage there is announced again (it used to park silently)."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=1.2 * GB)
    rk = TS.root_key(str(og_tmp / "dl"))
    a = _add(sched, og_tmp, 0)
    sched._tick()
    assert a.local_wait == "disk" and [w for w, _ in sched.locals] == ["disk"]
    sched._tick()
    assert rk in sched._disk_holds and len(sched.locals) == 1, "still waiting: the same shortage"
    sched.cancel(a.id)
    sched._tick()
    assert sched._disk_holds == {} and ("disk", rk) not in sched._announced
    b = _add(sched, og_tmp, 1)
    sched._tick()
    assert b.local_wait == "disk" and [w for w, _ in sched.locals] == ["disk", "disk"]
    sched.remove(b.id)                                       # 删除 instead of 取消: the same
    sched._tick()
    assert sched._disk_holds == {} and sched._announced == set()
    # the drive: the same for a paused task
    monkeypatch.setattr(S, "root_available", lambda path: False)
    c = _add(sched, og_tmp, 2)
    sched._tick()
    assert c.local_wait == "root" and sched.locals[-1][0] == "root"
    sched.pause(c.id)
    sched._tick()
    assert sched._root_holds == {} and sched._announced == set()
    d = _add(sched, og_tmp, 3)
    sched._tick()
    assert d.local_wait == "root" and [w for w, _ in sched.locals] == ["disk", "disk", "root", "root"]


def test_one_shortage_is_never_announced_twice(bare, og_tmp, disk):
    """(integration) While a task of that drive still waits or runs, the gate's announcement stays: the hourly retry of
    a full disk whose numbers cannot be trusted (its tasks run while the hold is gone), a running task that hits the
    same full disk after the waiting ones were cancelled, and a pass of the gates in between."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=50 * GB)                                       # the drive's numbers contradict the failure
    st = _running(sched, og_tmp)
    sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert sched.locals == [("disk", S.DISK_BLIND_NOTICE)]
    sched.clock.t += S.DISK_RETRY + 1
    assert _tick_started(sched, 1) and st.status == S.RUNNING and sched._disk_holds == {}
    sched._tick()                                            # (it runs: the announcement stays)
    sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert st.local_wait == "disk" and len(sched.locals) == 1, "the hourly retry failed again: the same episode"
    # the waiting task is cancelled while another one of the drive runs, which then hits the full disk
    r = _running(sched, og_tmp, 1)
    sched.cancel(st.id)
    sched._tick()
    assert sched._disk_holds and len(sched.locals) == 1
    sched._finish(r, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert r.local_wait == "disk" and len(sched.locals) == 1
    # 「仍然继续」 ends the episode (G3): the disk really full afterwards is told once more -- and only once
    assert sched.go_on_disk() == 1 and _tick_started(sched, 2)
    sched._tick()
    sched._finish(r, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    sched._tick()
    assert r.local_wait == "disk" and len(sched.locals) == 2


def test_the_tiktok_full_disk_never_reaches_the_platform_failure_path(bare, og_tmp, disk):
    """Three TikTok tasks fail with what run_gallery_dl raises on a full disk: waiting, no automatic update, no
    「平台多次失败」 (the scout's E4 would have triggered both)."""
    sched = bare
    disk(free=0.2 * GB)
    err = DiskFullError("磁盘空间不足：OSError: [Errno 28] No space left on device")
    ev = worker.refined_event(worker.error_event_for(err), err)
    tasks = []
    for i in range(3):
        st = sched.add(TaskSpec(url=f"https://www.tiktok.com/@user{i}", platform="tiktok", kind="profile",
                                out_dir=str(og_tmp / "dl")))
        st.status = S.RUNNING
        sched._finish(st, [ev["msg"]], False, kind=kind_from_event(ev), local=ev["local"])
        tasks.append(st)
    assert all(t.status == S.QUEUED and t.local_wait == "disk" for t in tasks)
    assert sched.updates == [] and sched.notices == [] and sched._failures == {}


# ====================================================================== probes outside the lock, cached
def test_a_slow_disk_usage_never_holds_the_lock(bare, og_tmp, monkeypatch):
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    monkeypatch.setattr(S, "PROBE_WAIT", 5.0)                # the pass waits for the whole probe (not just 0.3 s)
    inside = threading.Event()

    def slow(path):
        inside.set()
        time.sleep(1.0)
        return _usage(50 * GB)

    monkeypatch.setattr(shutil, "disk_usage", slow)
    _add(sched, og_tmp)
    t = threading.Thread(target=sched._tick)
    t.start()
    assert inside.wait(5)
    t0 = time.monotonic()
    sched.snapshot()
    waited = time.monotonic() - t0
    t.join(5)
    assert waited < 0.5, f"snapshot() waited {waited:.2f} s for the disk check"
    # ... and a failed attempt's look at the room left (before _finish's lock)
    inside.clear()
    st = _running(sched, og_tmp, 1)
    t = threading.Thread(target=sched._finish, args=(st, [DISK_MSG], False))
    t.start()
    assert inside.wait(5)
    t0 = time.monotonic()
    sched.snapshot()
    waited = time.monotonic() - t0
    t.join(5)
    assert waited < 0.5, f"snapshot() waited {waited:.2f} s for the disk check of a failed attempt"
    assert st.status == S.QUEUED and st.local_wait == "disk"


def test_a_slow_root_check_before_a_start_never_holds_the_lock(bare, og_tmp, monkeypatch):
    sched = bare
    monkeypatch.setattr(S, "PROBE_WAIT", 5.0)                # the pass waits for the whole probe (not just 0.3 s)
    inside = threading.Event()

    def slow_root(path):
        inside.set()
        time.sleep(1.0)
        return True

    monkeypatch.setattr(S, "root_available", slow_root)
    _add(sched, og_tmp)
    t = threading.Thread(target=sched._tick)
    t.start()
    assert inside.wait(5)
    t0 = time.monotonic()
    sched.snapshot()
    waited = time.monotonic() - t0
    t.join(5)
    assert waited < 0.5, f"snapshot() waited {waited:.2f} s for the root check"


def test_a_task_added_while_the_gates_are_probed_waits_as_well(bare, og_tmp, disk, monkeypatch):
    """(review) The gates probe outside the lock: a task added meanwhile (a subscription batch) is not in that pass's
    list, yet its drive is below 保留空间 -- it must not start (it used to, spending a worker and a listing on a full
    drive); the next pass gives it the gate text."""
    sched = bare
    sched.get_reserve_gb = lambda: 2.0
    disk(free=1 * GB)
    a = _add(sched, og_tmp, 0)
    sched._tick()
    assert a.local_wait == "disk"
    monkeypatch.setattr(S, "PROBE_WAIT", 5.0)
    inside = threading.Event()

    def slow_root(path):
        inside.set()
        time.sleep(0.5)
        return True

    monkeypatch.setattr(S, "root_available", slow_root)
    t = threading.Thread(target=sched._tick)
    t.start()
    assert inside.wait(5)
    b = _add(sched, og_tmp, 1)                               # while that pass probes the drive
    t.join(5)
    time.sleep(0.2)
    assert sched.started == [] and b.status == S.QUEUED
    sched._tick()
    assert b.local_wait == "disk" and b.message.startswith(S.DISK_WAIT_PREFIX) and sched.started == []


def test_probes_are_cached_per_target(bare, og_tmp, disk, monkeypatch):
    sched = bare
    sched._probes.ttl = 30.0
    sched.get_reserve_gb = lambda: 2.0
    roots: list = []
    monkeypatch.setattr(S, "root_available", lambda path: roots.append(path) or True)
    disk(free=50 * GB)
    sched.set_paused(True)
    for i in range(3):
        _add(sched, og_tmp, i)
    sched.get_limits = lambda: (0, {})                       # nothing may start: only the gates are looked at
    for _ in range(5):
        sched._tick()
    assert len(roots) == 1 and disk.state["calls"] == 1, "at most once per PROBE_TTL per target"
    sched._probes.forget(("disk", TS.root_key(str(og_tmp / "dl"))))
    sched._tick()
    assert disk.state["calls"] == 2


def test_probe_cache_waits_at_most_and_finishes_in_the_background():
    cache = TS.ProbeCache(ttl=30.0)
    gate = threading.Event()

    def slow():
        gate.wait(5)
        return "late"

    t0 = time.monotonic()
    assert cache.get("k", slow, wait=0.1) is None and time.monotonic() - t0 < 1.0
    assert cache.get("k", lambda: "second", wait=0.1) is None, "one probe per key at a time"
    gate.set()
    assert _wait(lambda: cache.peek("k") == "late", 5)
    assert cache.get("k", lambda: "never") == "late", "cached"
    assert cache.get("boom", lambda: 1 / 0) is None, "a probe that raises is unknown"
    cache.put("k", "fresh")
    assert cache.get("k", lambda: "never") == "fresh"


def test_probe_cache_gives_the_last_answer_while_a_new_probe_runs():
    """What the gates and the network check after a TRANSIENT failure go by: an answer older than the TTL starts a new
    probe, and until that one answers the last answer (of any age) comes back -- a slow name server on a dead network
    says "down" only after seconds."""
    cache = TS.ProbeCache(ttl=0.2)
    cache.put("k", False)
    assert cache.get("k", lambda: "never") is False, "a fresh result: cached"
    time.sleep(0.3)
    gate = threading.Event()

    def slow():
        gate.wait(5)
        return True

    assert cache.get("k", slow, wait=0.05) is False, "older than the TTL, the new probe still running: the last answer"
    gate.set()
    assert _wait(lambda: cache.peek("k") is True, 5)
    assert cache.get("k", lambda: "never", wait=0.05) is True


# ====================================================================== GUI: notice, 「仍然继续」, settings
@pytest.fixture
def win(request, fresh_appdata, og_tmp, monkeypatch):
    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw
    from cozone.gui.main_window import MainWindow

    qt_helpers.silence_message_boxes(mw)
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.health_probe = False
    w = MainWindow(s)
    w._set_paused(True)
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: None)
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def test_the_disk_notice_has_its_key_and_three_buttons(win, monkeypatch):
    from cozone.gui import mw_tasks as MT

    got: list = []
    monkeypatch.setattr(win, "notify", lambda text, **kw: got.append((text, kw)))
    win._on_local_problem("disk", S.DISK_BLIND_NOTICE)
    text, kw = got[-1]
    assert text == S.DISK_BLIND_NOTICE and kw["key"] == "local:disk" and kw["tray"] is True
    assert kw["title"] == "磁盘空间不足" and kw["level"] == "warn"
    assert [a[0] for a in kw["actions"]] == [MT.ACTION_OPEN_DIR, MT.ACTION_CLEANUP, MT.ACTION_GO_ON]
    assert kw["sig"], "a disk episode pops its own balloon"
    win._on_local_problem("root", "下载目录不可用：Q:\\dl")
    assert got[-1][1]["key"] == "local:root" and [a[0] for a in got[-1][1]["actions"]] == [MT.ACTION_SETTINGS]
    win._on_local_problem("net", S.NET_NOTICE.format(what="微博的域名解析失败"))
    assert got[-1][1]["key"] == "local:net" and got[-1][1]["actions"] is None and got[-1][1]["sig"] == ""
    n = len(got)
    win._on_local_problem("weird", "x")                     # an unknown cause: logged only
    assert len(got) == n


def test_local_notice_texts_never_repeat_their_title(win):
    """(final review ux-10) The bar shows 「<title>：<text>」: the texts start after the title (they used to read
    「磁盘空间不足：磁盘空间不足，…」 / 「下载目录不可用：下载目录不可用：…」 /
    「网络不可用：网络不可用（微博 的…）」)."""
    from cozone.gui import mw_tasks as MT

    texts = {"disk": [S.DISK_FULL_NOTICE.format(free="（剩余 0.1 GB）", need="3 GB"), S.DISK_BLIND_NOTICE,
                      S.DISK_LOW_NOTICE.format(free="1 GB", reserve="2 GB", need="3 GB"),
                      S.DISK_BIG_NOTICE.format(free="3.5 GB", reserve="2 GB")],
             "root": [S.ROOT_NOTICE.format(path="E:\\下载\\OmniGrab")],
             "net": [S.NET_NOTICE.format(what=S.net_what("weibo", ("dns", "weibo.com"))),
                     S.NET_NOTICE.format(what=S.net_what("x", ("proxy", "127.0.0.1", 7890)))]}
    for what, items in texts.items():
        title = MT.LOCAL_TITLES[what]
        for text in items:
            win._on_local_problem(what, text)
            assert win.notices.current == f"{title}：{text}" and not text.startswith(title), text
    assert S.net_what("weibo", ("dns", "weibo.com")) == "微博的域名解析失败"
    assert "再次暂停" not in MT.GO_ON_NOTICE + MT.GO_ON_NONE, "such tasks wait (已暂停 is another state)"


def test_go_on_and_cleanup_buttons(win, monkeypatch, og_tmp):
    called: list = []
    monkeypatch.setattr(win.sched, "go_on_disk", lambda: called.append("go") or 2)
    texts: list = []
    monkeypatch.setattr(win, "notify", lambda text, **kw: texts.append(text))
    assert win._local_go_on() == 2 and called == ["go"] and "继续下载 2 个任务" in texts[-1]
    dlg = win._local_cleanup()
    assert dlg is None
    m = win._maint_dlg
    assert m is not None and m.tabs.tabText(m.tabs.currentIndex()) == "清理"
    m.wait_idle(15)
    m.close()


def test_go_on_with_nothing_waiting_says_what_it_did(win, monkeypatch):
    """「仍然继续」 clicked after the wait ended: no 「继续下载 0 个任务」 -- the reserve check is off all the same."""
    from cozone.gui import mw_tasks as MT

    texts: list = []
    monkeypatch.setattr(win, "notify", lambda text, **kw: texts.append(text))
    assert win._local_go_on() == 0 and texts == [MT.GO_ON_NONE]
    assert "0 个" not in texts[0] and "不检查保留空间" in texts[0] and "真的写满时会再次等待" in texts[0]


def test_a_problem_that_is_over_leaves_the_bar_and_does_not_come_back(win, monkeypatch):
    """(integration) ``_on_local_over``: the warning of a problem that is over leaves the bar -- it used to stay until ✕
    and to come back 15 s after every routine notice, hours after the recovery.  "back" says so for a few seconds,
    "idle" (nobody waits any more) says nothing; the history keeps the warning.  「仍然继续」 ends the disk one."""
    from cozone.gui import mw_tasks as MT

    bar = win.notices
    win._on_local_problem("net", S.NET_NOTICE.format(what="微博的域名解析失败"))
    win.notify("订阅自动更新：已加入 2 个任务", key="auto:queued")     # a routine notice covers it for a while
    assert bar.current.startswith("订阅自动更新") and bar.sticky.startswith("网络不可用")
    win._on_local_over("net", "back")
    assert bar.current == MT.LOCAL_BACK["net"] and bar.sticky == ""
    bar._expire()                                                     # (its timeout)
    assert bar.current == "" and bar.isHidden(), "the warning does not come back"
    assert any("网络不可用" in x for x in bar.history_lines()) and bar.count_of("local:net") == 1
    win._on_local_problem("root", S.ROOT_NOTICE.format(path="Q:\\dl"))
    assert bar.current.startswith("下载目录不可用")
    n = len(bar.history)
    win._on_local_over("root", "idle")
    assert bar.current == "" and bar.isHidden() and len(bar.history) == n
    win._on_local_problem("disk", S.DISK_BLIND_NOTICE)
    monkeypatch.setattr(win.sched, "go_on_disk", lambda: 0)
    win._local_go_on()
    assert bar.current == MT.GO_ON_NONE and bar.sticky == ""
    bar._expire()
    assert bar.current == "" and bar.isHidden()
    win._on_local_over("weird", "back")                               # an unknown kind: nothing
    assert bar.current == ""


def test_the_disk_notice_comes_back_after_other_important_notices_and_go_on_is_on_the_task(win, monkeypatch):
    """(final review lifecycle-4 / ux-5) The 磁盘空间不足 notice carries the only 「仍然继续」: a network outage notice
    or the daily 内核有新版本 notice used to replace it for good while the shortage went on.  Now it waits underneath
    and comes back with its three buttons once the one on top is over or dismissed (✕); the right-click menu of a task
    waiting for space offers 「仍然继续」 as well (also after ✕ on the disk notice itself)."""
    from PySide6.QtWidgets import QApplication, QMenu

    from cozone.gui import mw_dialogs
    from cozone.gui import mw_tasks as MT

    bar = win.notices
    buttons = [MT.ACTION_OPEN_DIR, MT.ACTION_CLEANUP, MT.ACTION_GO_ON]
    win._on_local_problem("disk", S.DISK_BLIND_NOTICE)
    assert bar.action_labels == buttons
    win._on_local_problem("net", S.NET_NOTICE.format(what="微博的域名解析失败"))
    assert bar.current.startswith("网络不可用") and bar.action_labels == [] and bar.held_keys == ["local:disk"]
    win._on_local_over("net", "back")
    assert bar.current == MT.LOCAL_BACK["net"]
    bar._expire()                                            # (its timeout)
    assert bar.current.startswith("磁盘空间不足") and bar.action_labels == buttons
    win._on_update_info({"gallery_dl": {"current": "1.29.0", "latest": "1.30.1", "update_available": True}})
    assert bar.current.startswith(mw_dialogs.UPDATE_HINT) and bar.held_keys == ["local:disk"]
    bar.clear()                                              # ✕ on the update notice
    assert bar.current.startswith("磁盘空间不足") and bar.action_labels == buttons and not bar.isHidden()
    bar.push("已添加 1 个链接", timeout_ms=4000)              # ✕ on a short notice over it keeps it as well
    bar.clear()
    assert bar.current.startswith("磁盘空间不足") and bar.action_labels == buttons
    bar.clear()                                              # ✕ on the disk notice itself: gone (the history keeps it)
    assert bar.current == "" and bar.isHidden() and bar.count_of("local:disk") == 1

    class _Menu(QMenu):
        last = None

        def exec(self, *a, **k):
            _Menu.last = self

    monkeypatch.setattr(MT, "QMenu", _Menu)
    st = win.sched.add(TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile", out_dir=win.s.out_dir))
    st.local_wait, st.message = "disk", S.disk_wait_text(None, 0, time.time() + 3600)
    other = win.sched.add(TaskSpec(url="https://weibo.com/u/2", platform="weibo", kind="profile",
                                   out_dir=win.s.out_dir))
    other.local_wait, other.message = "disk", st.message
    assert "右键任务「仍然继续」" in st.message
    QApplication.processEvents()
    win._reselect([st.id])
    win._context_menu(win.table.viewport().rect().center())
    acts = {a.text(): a for a in _Menu.last.actions() if not a.isSeparator()}
    # (final review ui-5) like the notice's button it lets every task waiting for space go: the entry says how many,
    # not the selection's count
    entry = MT.ACTION_GO_ON_TASK.format(n=2)
    assert entry in acts and acts[entry].toolTip() == MT.GO_ON_TASK_TIP and "不只是选中的" in MT.GO_ON_TASK_TIP
    acts[entry].trigger()
    assert st.local_wait == "" and other.local_wait == "" and bar.current == MT.GO_ON_NOTICE.format(n=2)


def test_the_scheduler_tells_the_window_when_the_network_is_back(win, monkeypatch):
    """The real chain: Scheduler._local_gates -> on_local_over -> Bridge.local_over -> _on_local_over (the gates only:
    the queue stays paused, no worker starts)."""
    from cozone.gui import mw_tasks as MT

    sched = win.sched
    up = {"v": False}
    monkeypatch.setattr(S, "net_reachable", lambda target: up["v"])
    monkeypatch.setattr(sched, "get_reserve_gb", lambda: 0.0)        # (this machine's real free space plays no part)
    sched._probes.ttl = 0.0
    st = sched.add(TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile", out_dir=win.s.out_dir))
    st.status = S.RUNNING
    sched._finish(st, ["NameResolutionError: getaddrinfo failed"], False, kind=ErrorKind.LOCAL, local="net")
    assert st.local_wait == "net" and _pump(lambda: win.notices.sticky.startswith("网络不可用"))
    up["v"] = True
    sched._local_gates(sched.clock())
    sched._report_overs()
    assert _pump(lambda: win.notices.current == MT.LOCAL_BACK["net"]) and win.notices.sticky == ""
    assert st.status == S.QUEUED and st.local_wait == ""


def _pump(pred, timeout: float = 5.0) -> bool:
    from PySide6.QtWidgets import QApplication

    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class _Shown(list):
    clock: dict


@pytest.fixture
def balloons(win, monkeypatch):
    """The tray balloons shown (title, text); the window's clock stands at noon (one day for the reminder policy)."""
    shown = _Shown()
    shown.clock = {"t": time.mktime(time.localtime()[:3] + (12, 0, 0, 0, 0, -1))}
    win._clock = lambda: shown.clock["t"]
    monkeypatch.setattr(win, "_tray_message", lambda title, text, force=False: shown.append((title, text)))
    return shown


def test_every_new_disk_or_drive_episode_pops_a_balloon_also_the_same_day(win, balloons, disk, og_tmp):
    """(integration) A full disk / a missing drive needs the user: the scheduler announces each episode once, and each
    one pops a balloon, also the second one of the day (the notify policy alone would wait for tomorrow).  The real
    chain: Scheduler._finish -> on_local -> Bridge -> _on_local_problem -> notify."""
    sched = win.sched
    disk(free=0.1 * GB)
    st = sched.add(TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile", out_dir=win.s.out_dir))
    st.status = S.RUNNING
    sched._finish(st, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert _pump(lambda: len(balloons) == 1) and balloons[0][0] == "磁盘空间不足"
    # the bar shows it with its three buttons, and it is one line of the history (no second, unmerged one)
    assert win.notices.current.startswith("磁盘空间不足：下载时写不进去")
    assert [b.text() for b in win.notices.action_buttons] == ["打开下载目录", "清理临时文件", "仍然继续"]
    assert len([x for x in win.notices.history_lines() if "写不进去" in x]) == 1
    sched.cancel(st.id)                                      # nobody waits any more: the episode is over
    assert _wait(lambda: not sched._disk_holds and not sched._announced, 5)
    st2 = sched.add(TaskSpec(url="https://weibo.com/u/2", platform="weibo", kind="profile", out_dir=win.s.out_dir))
    st2.status = S.RUNNING
    sched._finish(st2, [DISK_MSG], False, kind=ErrorKind.LOCAL, local="disk")
    assert _pump(lambda: len(balloons) == 2), balloons
    assert win.notices.count_of("local:disk") == 2
    # the drive: the same (each call of on_local is one episode)
    win._on_local_problem("root", S.ROOT_NOTICE.format(path="Q:\\dl"))
    win._on_local_problem("root", S.ROOT_NOTICE.format(path="Q:\\dl"))
    assert [t for t, _ in balloons] == ["磁盘空间不足"] * 2 + ["下载目录不可用"] * 2
    assert win.notices.count_of("local:root") == 2


def test_a_network_outage_pops_one_balloon_a_day(win, balloons):
    """A dead network heals by itself (sleep / wake): at most one balloon a day, every episode still in the history."""
    text = S.NET_NOTICE.format(what="微博的域名解析失败")
    win._on_local_problem("net", text)
    win._on_local_problem("net", text)
    assert balloons == [("网络不可用", text)] and win.notices.count_of("local:net") == 2
    line = next(x for x in win.notices.history_lines() if "网络不可用" in x)
    assert line.endswith("×2"), line
    balloons.clock["t"] += 86400                             # the next day: reminded once more
    win._on_local_problem("net", text)
    assert len(balloons) == 2 and win.notices.count_of("local:net") == 3


def test_the_reserve_setting_round_trips_through_the_dialog(win):
    from cozone.core.settings import Settings
    from cozone.gui.settings_dialog import SettingsDialog

    win.s.min_free_gb = 2.0
    dlg = SettingsDialog(win.s, win)
    assert dlg.min_free.value() == 2.0 and dlg.min_free.specialValueText() == "不检查"
    assert dlg.min_free.suffix() == " GB" and "0 = 不检查" in dlg.min_free.toolTip()
    dlg.min_free.setValue(5.5)
    dlg._save()
    assert win.s.min_free_gb == 5.5 and Settings.load().min_free_gb == 5.5 and win.sched.get_reserve_gb() == 5.5
    dlg.deleteLater()
    dlg = SettingsDialog(win.s, win)
    assert dlg.min_free.value() == 5.5
    dlg.min_free.setValue(0)
    dlg._save()
    assert Settings.load().min_free_gb == 0.0 and win.sched.get_reserve_gb() == 0.0
    dlg.deleteLater()

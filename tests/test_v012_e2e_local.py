"""v0.12 end to end: this machine's problems (a full disk, a missing download drive, a dead network) through the real
Scheduler, the real worker and an offscreen MainWindow - offline, every group's real code in one chain.

* the worker is the real ``core.worker.run_worker`` in this process: the scheduler's ``spawn_worker`` / ``feed_spec``
  / ``iter_events`` seams run it in a thread with a JSON copy of the spec (what the pipe carries) and hand its event
  lines back one by one, so ``Scheduler._run`` / ``_finish`` see exactly what a worker process prints; one scenario
  runs the real ``--worker`` process the scheduler starts (its own lookups and connections blocked)
* the engines are the real ones (G2) on the replay doubles of the engine test modules (test_engine_parsers,
  test_xhs_engine, test_dy_scroll, test_incremental_tiktok - imported, never edited); media files come from a
  127.0.0.1 server (Range requests honoured, every request logged)
* name lookups are this test's own: while the network is "down" ``socket.getaddrinfo`` fails like a dead network
  ([Errno 11001] getaddrinfo failed), while it is "up" it answers a TEST-NET-1 address (the suite's network guard
  refuses any connection to it and fails the test) - so nothing ever leaves this machine; the scheduler's own probe
  (``task_state.net_reachable``) asks these lookups
* the drive's free space is ``shutil.disk_usage`` faked; a full disk is a ``.part`` whose writes raise ENOSPC (as in
  test_disk_guard)

L1  a full disk half-way through a 微博 profile of an automatic batch: the task waits 「等待磁盘空间…」, one
    ``local:disk`` notice with its three buttons, no platform failure, no subscription failure, the batch stays open,
    the author folder is marked ``LOCAL_CUT_REASON`` (no failed / gaveup); space back -> it goes on by itself with a
    full scan that closes the gap, the batch settles
L2  a dead network: B站, 抖音, 微博, 小红书 and TikTok (real gallery-dl) all wait 「网络不可用，等待恢复」, no
    「平台多次失败」, no extractor update, no subscription failure; lookups work again -> every task starts and
    completes.  The same through a real worker process; and a 抖音 listing through the hidden browser that fails
    「HTTP 0」 while the probe says the network is down
L3  the download drive disappears while subscription tasks are queued: 「下载目录不可用，等待中」, one ``local:root``
    notice with 「修改下载目录」, nothing fails; the drive comes back -> they run.  It disappears while a task
    downloads: the files it cannot write are no failed files (MediaDownloader / yt-dlp stop as ``root``)
L4  保留空间 refuses a big file: the notice says the next file does not fit (``DISK_BIG_NOTICE``), the ``.part`` of an
    earlier run survives, 「仍然继续」 downloads it (resumed from that ``.part``)
L5  a restart while tasks wait at a gate (disk / root / net): tasks.json keeps them as queued tasks (``local_wait`` is
    runtime only), the new window waits again or goes on, no task is lost or duplicated
"""
from __future__ import annotations

import base64
import errno
import hashlib
import io
import json
import queue
import re
import shutil
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

import test_dy_scroll as TDS
import test_engine_parsers as TEP
import test_incremental_tiktok as TIT
import test_xhs_engine as TXE
from cozone.core import scheduler as S
from cozone.core import task_state as TS
from cozone.core import worker
from cozone.core.errors import LocalError, is_network_down
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import PLATFORMS, Settings, tasks_file
from cozone.core.subscriptions import sub_backoff_active
from cozone.engines import accounts, base, common
from cozone.engines import bilibili_engine as BLE
from cozone.engines import douyin_engine as DYE
from cozone.engines import gdl_runner as GDL
from cozone.engines import weibo_engine as WBE
from cozone.engines import xiaohongshu_engine as XE
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui import mw_tasks as MT
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

_SLEEP = time.sleep                     # (the tests cap time.sleep for the engines' pauses)
_REAL_NET_PROBE = TS.net_reachable      # (conftest stubs scheduler.net_reachable; these tests use the real probe)
GB, MB = TS.GB, 1024 * 1024
TEST_NET = "192.0.2.1"                  # what a lookup answers while the network is "up" (never connected)
WEIBO = "https://weibo.com/u/2803301701"
BILI = "https://space.bilibili.com/528182630"
DOUYIN = f"https://www.douyin.com/user/{TDS.SEC}"
TIKTOK = f"https://www.tiktok.com/@{TIT.USER}"
XHS_NOTE = TXE.note_url(TXE.IMG_ID)
FOLDERS = {"weibo": ("weibo", "人民日报"), "bilibili": ("bilibili", "叨叨冯聊音乐"), "douyin": ("douyin", "测试用户"),
           "tiktok": ("tiktok", TIT.USER), "xiaohongshu": ("xiaohongshu", "呆猫八条")}


def pump(pred, timeout: float = 20.0) -> bool:
    """Run the GUI event loop until ``pred()`` (queued scheduler signals reach the window on this thread)."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if pred():
            return True
        _SLEEP(0.02)
    QApplication.processEvents()
    return pred()


def states(tasks) -> list:
    return [(t.spec.platform, t.status, t.local_wait, t.retries, t.message[:80]) for t in tasks]


# ====================================================================== fixtures: the machine
@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    """Real writes; the engines' pauses and the downloader's back-off capped; no hidden browser; short retry delay."""
    from gallery_dl.extractor import common as gcommon

    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setattr(base, "RETRY_BACKOFF_STEP", 0.01)
    monkeypatch.setattr(base, "RETRY_BACKOFF_MAX", 0.02)
    monkeypatch.setattr(time, "sleep", lambda s=0: _SLEEP(min(max(float(s or 0), 0.0), 0.02)))
    monkeypatch.setattr(XE, "MIN_SLEEP", 0.0)
    monkeypatch.setattr(gcommon.Extractor, "sleep", lambda self, *a, **k: None)
    monkeypatch.setattr(gcommon.Extractor, "wait", lambda self, *a, **k: None)
    monkeypatch.setenv("OG_FORCE_LITE", "1")              # no hidden browser (抖音 / 小红书)
    monkeypatch.setenv("OG_DY_SERVICE", "0")
    monkeypatch.setattr(S, "RETRY_DELAY", 1.0)
    accounts._reset_for_tests()
    yield
    accounts._reset_for_tests()


class Net:
    """``up`` False: every lookup of a real name fails like a dead network; True: it answers ``TEST_NET``."""

    def __init__(self):
        self.up = True
        self.looked: list[str] = []


@pytest.fixture
def net(monkeypatch, network_guard):
    n = Net()
    real_gai, real_ghbn, real_ghbn_ex = socket.getaddrinfo, socket.gethostbyname, socket.gethostbyname_ex
    loop = network_guard.is_loopback

    def lookup(host) -> None:
        n.looked.append(str(host))
        if not n.up:
            raise socket.gaierror(11001, "getaddrinfo failed")

    def getaddrinfo(host, port=None, *a, **k):
        if loop(host):
            return real_gai(host, port, *a, **k)
        lookup(host)
        p = port if isinstance(port, int) else int(port) if str(port or "").isdigit() else 443
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (TEST_NET, p))]

    def gethostbyname(host):
        if loop(host):
            return real_ghbn(host)
        lookup(host)
        return TEST_NET

    def gethostbyname_ex(host):
        if loop(host):
            return real_ghbn_ex(host)
        lookup(host)
        return str(host), [], [TEST_NET]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "gethostbyname", gethostbyname)
    monkeypatch.setattr(socket, "gethostbyname_ex", gethostbyname_ex)
    monkeypatch.setattr(S, "net_reachable", _REAL_NET_PROBE)      # the scheduler's real probe asks these lookups
    return n


@pytest.fixture
def disk(monkeypatch):
    """``disk(free=…)``: what shutil.disk_usage says from now on (every drive); 50 GB free of 100 GB to begin with."""
    state = {"free": 50 * GB, "total": 100 * GB}

    def usage(path):
        total, free = int(state["total"]), int(state["free"])
        return SimpleNamespace(total=total, used=total - free, free=free)

    def set_(free=None, total=None):
        if free is not None:
            state["free"] = free
        if total is not None:
            state["total"] = total

    monkeypatch.setattr(shutil, "disk_usage", usage)
    set_.state = state
    return set_


class _FullFile:
    """A ``.part`` opened on a full disk: every write raises ENOSPC."""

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
def full_disk(monkeypatch, disk):
    """``full_disk(after=N)``: the first N ``.part`` files are written, every later one hits a full disk (and the
    drive says 0.1 GB free from then on); ``full_disk(None)``: writes work again."""
    real_open = open
    state = {"after": None, "parts": 0, "full": 0}
    lock = threading.Lock()

    def fake_open(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        if str(file).endswith(".part") and any(c in mode for c in "wa+"):
            with lock:
                state["parts"] += 1
                full = state["after"] is not None and state["parts"] > state["after"]
                state["full"] += full
            if full:
                disk(free=int(0.1 * GB))
                return _FullFile(f)
        return f

    def set_(after=0):
        state["after"], state["parts"] = after, 0

    monkeypatch.setattr(base, "open", fake_open, raising=False)
    set_.state = state
    return set_


# ====================================================================== the media site (127.0.0.1)
def site_path(remote: str) -> str:
    """The site's path of a remote media URL (it carries the URL, so a worker process can build it as well)."""
    return "/r/" + base64.urlsafe_b64encode(remote.encode("utf-8")).decode("ascii")


class Site:
    """Media files for every remote URL the engines ask for (``site_path``): a deterministic body per URL (``sizes``:
    URL substring -> size), Range requests honoured (206), each request logged in ``hits`` as (remote URL, Range)."""

    def __init__(self):
        self.port = 0
        self.sizes: dict[str, int] = {}
        self.hits: list[tuple[str, str]] = []
        self.http = requests.Session()
        self.http.trust_env = False

    def size_of(self, remote: str) -> int:
        return next((n for k, n in self.sizes.items() if k in remote), 48 * 1024)

    def body(self, remote: str) -> bytes:
        n = self.size_of(remote)
        seed = hashlib.sha1(remote.encode("utf-8")).digest()
        return (seed * (n // len(seed) + 1))[:n]

    def local(self, remote: str) -> str:
        return f"http://127.0.0.1:{self.port}{site_path(remote)}"

    @staticmethod
    def remote_of(path: str) -> str:
        p = path.split("?", 1)[0]
        if not p.startswith("/r/"):
            return ""
        try:
            return base64.urlsafe_b64decode(p[3:].encode("ascii")).decode("utf-8")
        except (ValueError, UnicodeError):
            return ""

    def proxy(self, method, url, kw):
        """A FakeSession responder: the real file from this site (a real streamed ``requests`` response)."""
        hdr = {k: v for k, v in dict(kw.get("headers") or {}).items() if k.lower() == "range"}
        return self.http.get(self.local(url), headers=hdr, stream=True, timeout=10)

    def session(self) -> "SiteSession":
        return SiteSession(self)

    def ranges(self, part: str) -> list[str]:
        return [r for u, r in self.hits if part in u]


class SiteSession:
    """A downloader session whose every request goes to the site."""

    def __init__(self, site: Site):
        self.site = site
        self.headers: dict = {}
        self.cookies = requests.cookies.RequestsCookieJar()
        self.proxies: dict = {}

    def get(self, url, **kw):
        return self.site.proxy("GET", url, kw)

    def head(self, url, **kw):
        return self.site.http.head(self.site.local(url), timeout=10)

    def mount(self, *a, **k):
        pass

    def close(self):
        pass


@pytest.fixture(scope="module")
def site():
    s = Site()

    class H(BaseHTTPRequestHandler):
        def _answer(self, head: bool) -> None:
            remote = s.remote_of(self.path)
            body = s.body(remote)
            rng = self.headers.get("Range") or ""
            s.hits.append((remote, rng))
            m = re.match(r"bytes=(\d+)-(\d*)$", rng.strip())
            if m:
                a = int(m.group(1))
                b = min(int(m.group(2)) if m.group(2) else len(body) - 1, len(body) - 1)
                if a >= len(body):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(body)}")
                    self.end_headers()
                    return
                chunk = body[a:b + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {a}-{b}/{len(body)}")
            else:
                chunk = body
                self.send_response(200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            if not head:
                try:
                    self.wfile.write(chunk)
                except OSError:
                    pass

        def do_GET(self):  # noqa: N802
            self._answer(False)

        def do_HEAD(self):  # noqa: N802
            self._answer(True)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True, name="e2e-site").start()
    s.port = srv.server_address[1]
    yield s
    srv.shutdown()
    s.http.close()


@pytest.fixture
def media(site):
    site.sizes.clear()
    site.hits.clear()
    return site


# ====================================================================== the worker, in this process
class _Pipe:
    def __init__(self, q: queue.Queue):
        self.q = q

    def write(self, s):
        for line in str(s).splitlines():
            if line.strip():
                self.q.put(line)

    def flush(self):
        pass


class _Proc:
    """What ``spawn_worker`` returns: ``feed_spec`` starts the real run_worker in a thread, its stdout is a queue."""
    pid = 0

    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None
        self.killed = False

    def poll(self):
        return None if self.thread is None or self.thread.is_alive() else 0

    def wait(self, timeout=None):
        if self.thread is not None:
            self.thread.join(timeout)
        return 0


class InProcWorkers:
    def __init__(self):
        self.runs: list[tuple[str, TaskSpec]] = []        # (task id, the spec its worker got), every attempt
        self.procs: list[_Proc] = []
        self._lock = threading.Lock()

    def spawn(self, job=None) -> _Proc:
        p = _Proc()
        with self._lock:
            self.procs.append(p)
        return p

    def feed(self, proc: _Proc, spec: TaskSpec) -> None:
        mine = TaskSpec.from_json(spec.to_json())         # what the worker process reads from its stdin
        with self._lock:
            self.runs.append((spec.id, mine))

        def run():
            try:
                worker.run_worker(mine, Emitter(_Pipe(proc.q)))
            except BaseException as e:  # noqa: BLE001 - a dying worker: a line of output, then EOF
                proc.q.put(f"in-process worker died: {type(e).__name__}: {e}")
            finally:
                proc.q.put(None)

        proc.thread = threading.Thread(target=run, daemon=True, name=f"e2e-worker-{spec.id}")
        proc.thread.start()

    @staticmethod
    def events(proc: _Proc):
        while True:
            line = proc.q.get()
            if line is None:
                return
            yield parse_line(line)

    @staticmethod
    def kill(proc) -> None:
        proc.killed = True                                # (a thread cannot be killed; it ends on its own)

    def count(self, task_id: str) -> int:
        return sum(1 for i, _ in self.runs if i == task_id)

    def specs(self, task_id: str) -> list[TaskSpec]:
        return [s for i, s in self.runs if i == task_id]

    def join(self, timeout: float = 15.0) -> None:
        for p in list(self.procs):
            p.wait(timeout)


@pytest.fixture
def workers(monkeypatch):
    w = InProcWorkers()
    monkeypatch.setattr(S, "spawn_worker", w.spawn)
    monkeypatch.setattr(S, "feed_spec", w.feed)
    monkeypatch.setattr(S, "iter_events", w.events)
    monkeypatch.setattr(S, "_kill_tree", w.kill)
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    yield w
    w.join()


# ====================================================================== the window
def _close(w: MainWindow) -> None:
    if getattr(w, "_e2e_closed", False):
        return
    w._e2e_closed = True
    for t in w.findChildren(QTimer):
        t.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()
    try:
        w.tray.hide()
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture
def make_win(app, fresh_appdata, og_tmp, monkeypatch, workers, net, disk):
    """``make_win(**settings)`` -> an offscreen MainWindow whose queue runs (in-process workers).  ``w.notified``: every
    notice (text, kwargs), ``w.balloons``: every balloon, ``w.updates``: automatic extractor updates (none may run),
    ``w.platform_failures``: every call of ``Scheduler._platform_failure``."""
    made: list[MainWindow] = []
    failures: list = []
    real_pf = S.Scheduler._platform_failure

    def spy_pf(self, st, err):
        failures.append((st.spec.platform, err))
        return real_pf(self, st, err)

    monkeypatch.setattr(S.Scheduler, "_platform_failure", spy_pf)

    def make(restore: bool = False, **kw) -> MainWindow:
        s = Settings.load()
        s.out_dir = str(og_tmp / "dl")
        s.restore_tasks = restore
        s.check_updates = False
        s.health_probe = False
        s.tray_notify = True
        s.file_workers = 1
        s.chunks_per_file = 1
        s.sleep = {p: 0.0 for p in PLATFORMS}
        s.proxy_policy = {p: "direct" for p in PLATFORMS}
        s.max_tasks = 6
        s.auto_retry = 1
        s.load_errors = []
        for k, v in kw.items():
            setattr(s, k, v)
        w = MainWindow(s)
        w.balloons, w.notified, w.updates = [], [], []
        w._tray_message = lambda title, text, force=False: w.balloons.append((title, text))
        real_notify = w.notify

        def notify(text, **k):
            w.notified.append((text, k))
            return real_notify(text, **k)

        w.notify = notify
        w.sched._probes.ttl = 0.0                       # every pass looks again (the cache has its own tests)
        w.sched.check_updates = lambda: True            # an automatic extractor update would run ...
        w.sched.apply_updates = lambda: w.updates.append(1) or {}       # ... and be counted here
        w.sched.last_update_time = lambda: 0.0
        w.platform_failures = failures
        made.append(w)
        return w

    yield make
    for w in made:
        _close(w)


def notes(w, key: str) -> list[tuple[str, dict]]:
    return [(t, k) for t, k in w.notified if k.get("key") == key]


def titled(w, title: str) -> list[str]:
    return [t for t, k in w.notified if k.get("title") == title]


def queued_tasks(w, before=()) -> list[S.TaskState]:
    return [t for i, t in w.sched.tasks.items() if i not in before]


def assert_never_a_platform_problem(w) -> None:
    assert w.platform_failures == [], w.platform_failures
    assert w.updates == [] and w.sched._failures == {} and w.sched._notified == set()
    assert w.sched.cooldown_until == {} and w.sched.throttle == {}
    assert titled(w, "平台多次失败") == []


def assert_subscription_clean(w, url: str, ran: bool = False) -> None:
    sub = w.subs.find(url)
    assert sub is not None and sub.fail_streak == 0 and sub.local_at == 0 and sub.local_error == "", sub
    assert not sub_backoff_active(sub) and sub.last_error == "" and sub.alert_kind == ""
    if ran:
        assert sub.last_outcome == "ok" and sub.last_ok and sub.last_run > 0, sub
    else:
        assert sub.last_outcome == "" and sub.last_run == 0, sub


# ====================================================================== the platforms (replay doubles)
def serve_weibo(mp, site: Site) -> list:
    """微博: the recorded API answers (test_engine_parsers.wb_session), the media from the site."""
    made: list = []

    def session(spec, headers=None):
        s = TEP.wb_session()
        s.route(lambda m, u, kw: "/ajax/" not in u and "passport.weibo.com" not in u, site.proxy)
        made.append(s)
        return s

    mp.setattr(WBE, "make_session", session)
    return made


class _Ytdl:
    """B站's yt-dlp runner double: what ``_grab`` below saves goes through it."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.ok = self.skip = self.fail = self.capped = 0
        self.login_problem = False
        self.last_error = self.quality_note = ""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _bili_grab(self, yr: _Ytdl, url: str, playlistend=None) -> bool:
    """yt-dlp downloading one video: one file, reported like YtdlRunner reports it."""
    bvid = url.rstrip("/").rsplit("/", 1)[-1]
    path = yr.folder / f"{bvid}.mp4"
    self.em.add_total(1)
    if path.exists():
        self.em.file("skip", str(path), "已存在")
        yr.skip += 1
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + bvid.encode("ascii"))
    self.em.file("ok", str(path))
    yr.ok += 1
    return True


def serve_bilibili(mp, n: int = 3) -> None:
    """B站: the recorded API answers (wbi refused, the listing from recArchivesByKeywords), ``n`` videos."""
    arch = TEP.load("bilibili", "space_archives_page1")["archives"][:n]
    archives = {"archives": arch, "page": {"num": 1, "size": n, "total": n}}
    mp.setattr(BLE, "make_session", lambda spec, headers=None: TEP.bl_session(archives=archives))
    mp.setattr(BLE.BilibiliEngine, "_runner", lambda self, folder, playlistend=None, date_filter=False: _Ytdl(folder))
    mp.setattr(BLE.BilibiliEngine, "_grab", _bili_grab)


def serve_douyin(mp, site: Site, n: int = 2) -> None:
    """抖音: the pure-Python client answers the profile and one listing page of ``n`` works (test_dy_scroll); the
    videos come from the site."""
    def client(proxy=None, cookiejar=None, log=None, **kw):
        page = {"aweme_list": [TDS.aw(i) for i in range(n)], "has_more": 0, "max_cursor": 0}
        return TDS.FakeCl([page], total=n)

    mp.setattr(DYE, "DyClient", client)
    mp.setattr(DYE, "browser_available", lambda: False)
    mp.setattr(DYE, "make_session", lambda spec, headers=None: site.session())


def douyin_file(out: Path, i: int) -> Path:
    aw = TDS.aw(i)
    return out / "douyin" / "测试用户" / f"{base.safe_name(DYE._date(aw) + '_' + aw['aweme_id'], 60)}_1.mp4"


def serve_tiktok(mp, site: Site, n: int = 3) -> TIT.FakeTikTok:
    """TikTok: real gallery-dl on the fake tiktok.com of test_incremental_tiktok, the native downloader on the site."""
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor import tiktok as gtt

    tt = TIT.FakeTikTok(n_posts=n, photo_every=0)
    mp.setattr(gcommon.Extractor, "request", lambda self, url, *a, **kw: tt.request(self, url, *a, **kw))
    mp.setattr(gtt.TiktokExtractor, "rehydration_data_cache", {})
    mp.setattr(gtt.TiktokExtractor, "rehydration_data_app_context_cache", {})
    mp.setattr(GDL, "make_session", lambda spec, headers=None: site.session())
    return tt


def serve_xhs(mp) -> None:
    """小红书: the recorded note page (test_xhs_engine.pages) and its image CDN double."""
    ps, ms = TXE.pages(h5=TXE.load("h5_note_images")), TXE.media()
    mp.setattr(XE, "make_session", lambda spec, headers=None: ms if headers else ps)

    def anonymous(spec):
        a = TXE.AnonSession(ps.handler)
        a.calls = ps.calls
        return a

    mp.setattr(XE, "anonymous_session", anonymous)


# ====================================================================== L1: a full disk half-way
def test_l1_a_full_disk_half_way_through_an_automatic_update_waits_and_goes_on_by_itself(
        make_win, workers, disk, full_disk, media, monkeypatch, og_tmp):
    """The 3rd of 4 files of a 微博 profile (an automatic batch, the timer's own path) hits a full disk."""
    serve_weibo(monkeypatch, media)
    w = make_win(sub_auto_hours=6)
    w.subs.add(WEIBO)
    full_disk(after=2)
    assert w._auto_update_tick(now=time.time()), "the timer queued the subscription"
    (st,) = queued_tasks(w)
    assert st.priority == S.PRIORITY_AUTO and st.id in w._auto_batch
    folder = og_tmp / "dl" / "weibo" / "人民日报"
    assert pump(lambda: st.local_wait == "disk" and notes(w, "local:disk"), 30), states([st])

    # waiting at the disk gate: QUEUED, no retry used, the two saved files kept, the gap recorded as this machine's
    assert (st.status, st.retries, st.error_kind) == (S.QUEUED, 0, "local")
    assert st.message == "等待磁盘空间：剩余 0.1 GB（保留 2 GB）" and st.interrupted and st.unfinished
    assert st.to_dict()["local_wait"] == "disk"
    assert len(list(folder.glob("*.mp4"))) == 2 and not list(folder.glob("*.part"))
    assert full_disk.state["full"] == 1, "the full disk was hit once: the rest of the pool was not tried"
    m = common.IncompleteMarker(folder).read()
    assert (m["kind"], m["reason"]) == (common.INTERRUPTED, common.LOCAL_CUT_REASON), m
    assert m["failed"] == [] and int(m.get("rounds") or 0) == 0 and int(m.get("stuck") or 0) == 0
    assert any("磁盘空间不足" in msg and "不算失败" in msg for _, _, msg in st.logs)
    # one notice, with its three buttons, in the bar and as a balloon
    ((text, kw),) = notes(w, "local:disk")
    assert text == S.DISK_FULL_NOTICE.format(free="（剩余 0.1 GB）", need="3 GB")
    assert (kw["title"], kw["level"], kw["tray"]) == ("磁盘空间不足", "warn", True)
    assert [a for a, _ in kw["actions"]] == [MT.ACTION_OPEN_DIR, MT.ACTION_CLEANUP, MT.ACTION_GO_ON]
    assert w.notices.count_of("local:disk") == 1 and w.balloons.count(("磁盘空间不足", text)) == 1
    assert "等待磁盘空间：剩余 0.1 GB（保留 2 GB），1 个任务等待" in w.sched.gate_text()
    # never the platform's problem, never the subscription's; the batch stays open
    assert_never_a_platform_problem(w)
    assert_subscription_clean(w, WEIBO)
    assert st.id in w._auto_batch and len(w._batches) == 1
    assert not [t for t, _ in w.notified if t.startswith("订阅自动更新完成")]
    # it keeps waiting (the gate is looked at again and again), no new attempt
    _SLEEP(1.2)
    assert pump(lambda: st.local_wait == "disk", 2) and workers.count(st.id) == 1

    # space back: it goes on by itself, scans everything, closes the gap, the batch settles
    full_disk(None)
    disk(free=50 * GB)
    assert pump(lambda: st.status == S.DONE, 30), states([st])
    assert workers.count(st.id) == 2
    assert workers.specs(st.id)[-1].options.stop_on_existing == 0, "the attempt after the wait scans everything"
    assert any("因本机问题中断" in msg for _, _, msg in st.logs)
    assert len(list(folder.glob("*.mp4"))) == 4 and not common.IncompleteMarker(folder).exists()
    assert st.message.startswith("完成：新下载 2，已存在 2") and not st.interrupted and st.local_wait == ""
    assert pump(lambda: not w._batches, 10)
    done = [t for t, _ in w.notified if t.startswith("订阅自动更新完成")]
    done_balloons = [b for b in w.balloons if b[0] == MS.AUTO_NEW_TITLE]
    last_new = w.subs.find(WEIBO).last_new
    assert len(done) == 1 and done[0].startswith("订阅自动更新完成：1 个订阅") and len(done_balloons) == 1, w.notified
    assert_subscription_clean(w, WEIBO, ran=True)
    assert_never_a_platform_problem(w)
    assert w.notices.count_of("local:disk") == 1

    # the gap is closed: the next automatic update is an ordinary incremental one, quiet (no balloon)
    n_balloons = len(w.balloons)
    before = set(w.sched.tasks)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (1, 0)
    (nxt,) = queued_tasks(w, before)
    assert pump(lambda: nxt.status == S.DONE and not w._batches, 30), states([nxt])
    assert workers.specs(nxt.id)[-1].options.stop_on_existing == w.s.stop_on_existing > 0
    assert not any("完整扫描" in msg for _, _, msg in nxt.logs) and (nxt.ok, nxt.skip) == (0, 4)
    assert len(w.balloons) == n_balloons and any("均无新内容" in x for x in w.notices.history_lines())

    # the batch counted what the run brought: 2 files before the full disk + 2 after it, 4 new works - the counters
    # of the attempt that hit the full disk must not get lost when the task goes back to the queue to wait
    assert done == [MS.AUTO_DONE_NEW.format(subs=1, files=4, works=4)], done
    assert done_balloons == [(MS.AUTO_NEW_TITLE, MS.AUTO_NEW_BALLOON.format(subs=1, works=4, files=4))]
    assert last_new == 4, "the subscription's 「上次新增」 counts the files of both attempts"


# ====================================================================== L2: a dead network
NET_PLATFORMS = ("bilibili", "douyin", "weibo", "tiktok", "xiaohongshu")


def _net_notice(platform: str) -> str:
    return S.NET_NOTICE.format(what=f"{TS._platform_label(platform)}的域名解析失败")


def test_l2_a_dead_network_parks_every_platform_and_every_task_goes_on_when_it_is_back(
        make_win, workers, net, media, monkeypatch, og_tmp):
    """B站 / 抖音 / 微博 / TikTok subscriptions (an automatic batch) and a pasted 小红书 note: the real engines meet a
    dead network (every name lookup fails), the real worker says ``local`` / ``net``, the scheduler parks each task at
    its platform's network gate."""
    net.up = False
    w = make_win()
    subs = [BILI, DOUYIN, WEIBO, TIKTOK]
    for u in subs:
        assert w.subs.add(u)[0] is not None
    before = set(w.sched.tasks)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (4, 0)
    w.sched.add(TaskSpec(url=XHS_NOTE, platform="xiaohongshu", kind="single", out_dir=w.s.out_dir,
                         options=w._task_options("xiaohongshu", 0)))
    tasks = queued_tasks(w, before)
    assert sorted(t.spec.platform for t in tasks) == sorted(NET_PLATFORMS)
    assert pump(lambda: all(t.local_wait == "net" for t in tasks)
                and len(notes(w, "local:net")) == len(tasks), 60), states(tasks)

    for t in tasks:
        assert (t.status, t.retries, t.error_kind, t.message) == (S.QUEUED, 0, "local", S.NET_WAIT), states([t])
        assert workers.count(t.id) == 1 and not t.auto_updated and S.PLATFORM_FAIL_NOTE not in t.message
        assert any(m.startswith("本机问题（网络不可用）：") and "不算失败" in m for _, _, m in t.logs), t.logs
        errs = [m for _, lvl, m in t.logs if lvl == "error"]
        assert errs and is_network_down(errs[-1]), (t.spec.platform, errs)     # the engine kept the network's text
    assert sorted(t for t, _ in notes(w, "local:net")) == sorted(_net_notice(p) for p in NET_PLATFORMS)
    assert all(k["title"] == "网络不可用" and k["tray"] for _, k in notes(w, "local:net"))
    assert w.notices.count_of("local:net") == len(tasks)
    assert [b for b in w.balloons if b[0] == "网络不可用"] == [("网络不可用", notes(w, "local:net")[0][0])], \
        "one balloon a day for the same key"
    assert f"{S.NET_WAIT}（{len(tasks)} 个任务）" in w.sched.gate_text()
    assert {TS.NET_PROBE_HOSTS[p] for p in NET_PLATFORMS} <= set(net.looked), "the gate's probe is a name lookup"
    out = og_tmp / "dl"
    assert not list(out.rglob(common.INCOMPLETE_FILE)), "a dead network is no gap of any listing"
    assert not [p for p in out.rglob("*") if p.is_file() and p.suffix in (".mp4", ".jpg", ".png", ".webp")]
    assert_never_a_platform_problem(w)
    for u in subs:
        assert_subscription_clean(w, u)
    assert {t.id for t in tasks if t.priority == S.PRIORITY_AUTO} <= w._auto_batch and len(w._batches) == 1
    _SLEEP(1.2)                                       # (passes of the loop: the probe keeps failing)
    assert pump(lambda: all(t.local_wait == "net" for t in tasks), 2)
    assert all(workers.count(t.id) == 1 for t in tasks)

    # the network is back (the platforms answer from their replays now): every task starts and completes
    serve_bilibili(monkeypatch)
    serve_douyin(monkeypatch, media)
    serve_weibo(monkeypatch, media)
    serve_tiktok(monkeypatch, media)
    serve_xhs(monkeypatch)
    net.up = True
    assert pump(lambda: all(t.status == S.DONE for t in tasks), 60), states(tasks)
    for t in tasks:
        assert t.ok >= 1 and t.fail == 0 and t.retries == 0 and workers.count(t.id) == 2, states([t])
        assert t.error_kind == "" and t.local_wait == "" and not t.net_probed
        folder = out.joinpath(*FOLDERS[t.spec.platform])
        assert folder.is_dir() and any(p.is_file() and not p.name.startswith(".") for p in folder.iterdir()), folder
    assert pump(lambda: not w._batches, 10)
    assert [t for t, _ in w.notified if t.startswith("订阅自动更新完成：4 个订阅")], w.notified
    for u in subs:
        assert_subscription_clean(w, u, ran=True)
    assert_never_a_platform_problem(w)
    assert not list(out.rglob(common.INCOMPLETE_FILE))


ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
REAL_SEAMS = {"spawn_worker": S.spawn_worker, "feed_spec": S.feed_spec, "iter_events": S.iter_events,
              "_kill_tree": S._kill_tree}
WORKER_SCRIPT = r'''"""The e2e worker process: the real ``--worker`` with this machine's network blocked (no lookup of a
real name, no connection off this machine).  Once the test says the network is back, 微博 answers from its replay
(test_engine_parsers.wb_session) and the media come from the test's 127.0.0.1 site."""
import base64
import os
import socket
import sys
import time

ROOT, TESTS = sys.argv[1], sys.argv[2]
sys.path[:0] = [ROOT, TESTS]
LOOP = {"localhost", "127.0.0.1", "::1", ""}
_gai, _connect, _sleep = socket.getaddrinfo, socket.socket.connect, time.sleep


def _loop(host) -> bool:
    if host is None:
        return True
    h = host.decode("ascii", "replace") if isinstance(host, (bytes, bytearray)) else str(host)
    return h.strip("[]").lower() in LOOP


def getaddrinfo(host, *a, **k):
    if _loop(host):
        return _gai(host, *a, **k)
    raise socket.gaierror(11001, "getaddrinfo failed")


def connect(self, address):
    if isinstance(address, tuple) and address and not _loop(address[0]):
        raise ConnectionRefusedError(10061, "blocked by the e2e worker")
    return _connect(self, address)


socket.getaddrinfo, socket.socket.connect = getaddrinfo, connect
socket.gethostbyname = lambda h: getaddrinfo(h, 0)[0][4][0]
time.sleep = lambda s=0: _sleep(min(max(float(s or 0), 0.0), 0.05))
with open(os.environ["OG_E2E_NET"], encoding="utf-8") as f:
    UP = f.read().strip() == "up"
if UP:
    import requests
    import test_engine_parsers as TEP
    from cozone.engines import weibo_engine as WBE

    http = requests.Session()
    http.trust_env = False
    site = "http://127.0.0.1:" + os.environ["OG_E2E_SITE"] + "/r/"

    def proxy(method, url, kw):
        hdr = {k: v for k, v in dict(kw.get("headers") or {}).items() if k.lower() == "range"}
        return http.get(site + base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii"), headers=hdr,
                        stream=True, timeout=10)

    def session(spec, headers=None):
        s = TEP.wb_session()
        s.route(lambda m, u, kw: "/ajax/" not in u and "passport.weibo.com" not in u, proxy)
        return s

    WBE.make_session = session
sys.argv = [sys.argv[0], "--worker"]
from cozone.__main__ import main  # noqa: E402

sys.exit(main())
'''


def test_l2_a_real_worker_process_waits_for_the_network_and_goes_on(make_win, net, media, monkeypatch, og_tmp):
    """The same through the ``--worker`` process the scheduler starts (``spawn_worker``, the spec on its stdin, its
    event stream on stdout): the process's own name lookups fail, the 微博 subscription waits at the network gate;
    the network is back -> a new worker process downloads the profile."""
    state = og_tmp / "net.txt"
    state.write_text("down", "utf-8")
    script = og_tmp / "e2e_worker.py"
    script.write_text(WORKER_SCRIPT, "utf-8")
    monkeypatch.setenv("OG_E2E_NET", str(state))
    monkeypatch.setenv("OG_E2E_SITE", str(media.port))
    for name, fn in REAL_SEAMS.items():                   # the real process seams (not the in-process ones)
        monkeypatch.setattr(S, name, fn)
    monkeypatch.setattr(S, "worker_command",
                        lambda: ([sys.executable, "-X", "utf8", str(script), str(ROOT), str(TESTS)], str(ROOT)))
    net.up = False
    w = make_win()
    w.subs.add(WEIBO)
    before = set(w.sched.tasks)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (1, 0)
    (st,) = queued_tasks(w, before)
    assert pump(lambda: st.local_wait == "net" and notes(w, "local:net"), 60), (states([st]), st.logs[-6:])
    assert (st.status, st.retries, st.error_kind, st.message) == (S.QUEUED, 0, "local", S.NET_WAIT)
    logs = "\n".join(m for _, _, m in st.logs)
    assert "识别为 微博" in logs and "getaddrinfo failed" in logs, "the worker process's own log and error"
    assert [t for t, _ in notes(w, "local:net")] == [_net_notice("weibo")]
    assert_never_a_platform_problem(w)
    assert_subscription_clean(w, WEIBO)
    # the network is back: a new worker process lists and downloads the profile
    state.write_text("up", "utf-8")
    net.up = True
    assert pump(lambda: st.status == S.DONE, 60), (states([st]), st.logs[-6:])
    folder = og_tmp / "dl" / "weibo" / "人民日报"
    assert st.ok == 4 and len(list(folder.glob("*.mp4"))) == 4
    assert pump(lambda: not w._batches, 10)
    assert_subscription_clean(w, WEIBO, ran=True)
    assert_never_a_platform_problem(w)


class _Http0Browser:
    """The hidden-browser signer on a dead network: its in-page request comes back with status 0 (the text
    ``DyBrowser.get_json`` raises then)."""
    ready_url = ""
    has_login_cookie = False

    def __init__(self):
        self.asked: list[str] = []

    def open(self, url, timeout=45):
        self.ready_url = url
        return {}

    def get_json(self, path, params, timeout=0, retries=3):
        self.asked.append(path)
        raise RuntimeError("抖音接口请求失败: HTTP 0 ")


def test_l2_a_listing_that_fails_http_0_while_the_probe_says_the_network_is_down_waits_for_it(
        make_win, workers, net, media, monkeypatch, og_tmp):
    """(S3) 抖音 lists through the hidden browser (Argus refuses the pure-Python client): on a dead network the page's
    request ends 「HTTP 0」, a TRANSIENT text that names no network.  The probe of the platform's host says the
    network is down: the task waits at the network gate instead of being retried and failed as the platform's."""
    net.up = False
    br = _Http0Browser()

    def client(proxy=None, cookiejar=None, log=None, **kw):
        cl = TDS.FakeCl([], total=None, browser=br)
        cl.argus_blocked = True
        return cl

    monkeypatch.setattr(DYE, "DyClient", client)
    monkeypatch.setattr(DYE, "make_session", lambda spec, headers=None: media.session())
    w = make_win()
    w.subs.add(DOUYIN)
    before = set(w.sched.tasks)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (1, 0)
    (st,) = queued_tasks(w, before)
    assert pump(lambda: workers.count(st.id) >= 1 and st.status != S.RUNNING, 20), states([st])
    assert pump(lambda: st.local_wait == "net", 8), (states([st]), [m for _, _, m in st.logs][-6:])
    assert (st.status, st.retries, st.message) == (S.QUEUED, 0, S.NET_WAIT) and br.asked
    assert notes(w, "local:net") and notes(w, "local:net")[0][0] == _net_notice("douyin")
    assert_never_a_platform_problem(w)
    assert_subscription_clean(w, DOUYIN)
    assert st.id in w._auto_batch
    # the network is back: the listing works again
    serve_douyin(monkeypatch, media)
    net.up = True
    assert pump(lambda: st.status == S.DONE, 30), states([st])
    assert st.ok == 2 and st.retries == 0
    assert pump(lambda: not w._batches, 10)
    assert_subscription_clean(w, DOUYIN, ran=True)
    assert_never_a_platform_problem(w)


# ====================================================================== L3: the download drive disappears
@pytest.fixture
def drive(monkeypatch, og_tmp):
    """The download drive (the root of og_tmp) as the scheduler sees it: ``drive.there`` False = unplugged."""
    root = TS.root_key(str(og_tmp / "dl"))
    real = S.root_available
    state = SimpleNamespace(there=True, asked=0)

    def root_available(out_dir):
        if TS.root_key(out_dir) == root:
            state.asked += 1
            return state.there
        return real(out_dir)

    monkeypatch.setattr(S, "root_available", root_available)
    monkeypatch.setattr(base, "root_available", root_available, raising=False)     # (the downloader's own look)
    return state


@pytest.fixture
def vanish(monkeypatch, drive):
    """``vanish(after=N)``: the first N ``.part`` files are written, then the drive is unplugged: the root checks say
    it is gone and every later write on it fails like a missing drive ([WinError 3]); ``vanish(None)``: it is back.
    ``unplug=False``: the writes fail the same way, but the drive is there (a folder that vanished, not the drive)."""
    real_open = open
    state = {"after": None, "parts": 0, "refused": 0, "unplug": True}
    lock = threading.Lock()

    def fake_open(file, mode="r", *a, **k):
        if str(file).endswith(".part") and any(c in mode for c in "wa+"):
            with lock:
                state["parts"] += 1
                gone = state["after"] is not None and state["parts"] > state["after"]
                state["refused"] += gone
            if gone:
                if state["unplug"]:
                    drive.there = False
                raise OSError(2, "系统找不到指定的路径。", str(file), 3)
        return real_open(file, mode, *a, **k)

    def set_(after=0, unplug=True):
        state["after"], state["parts"], state["refused"], state["unplug"] = after, 0, 0, unplug
        drive.there = True                              # (each phase begins with the drive there)

    monkeypatch.setattr(base, "open", fake_open, raising=False)
    set_.state = state
    return set_


def test_l3_the_download_drive_disappears_while_subscription_tasks_are_queued(
        make_win, workers, media, drive, monkeypatch, og_tmp):
    serve_weibo(monkeypatch, media)
    serve_bilibili(monkeypatch)
    w = make_win()
    for u in (WEIBO, BILI):
        w.subs.add(u)
    w._set_paused(True)                               # (an automatic batch is queued, nothing has started yet)
    before = set(w.sched.tasks)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (2, 0)
    tasks = queued_tasks(w, before)
    drive.there = False                               # the USB drive is unplugged
    w._set_paused(False)
    assert pump(lambda: all(t.local_wait == "root" for t in tasks) and notes(w, "local:root"), 20), states(tasks)

    for t in tasks:
        assert (t.status, t.message, t.retries, t.error_kind) == (S.QUEUED, S.ROOT_WAIT, 0, ""), states([t])
        assert t.to_dict()["local_wait"] == "root" and workers.count(t.id) == 0, "no worker for a missing drive"
    ((text, kw),) = notes(w, "local:root")
    assert text == S.ROOT_NOTICE.format(path=w.s.out_dir)
    assert (kw["title"], kw["level"], kw["tray"]) == ("下载目录不可用", "warn", True)
    assert [a for a, _ in kw["actions"]] == [MT.ACTION_SETTINGS] and kw["actions"][0][1] == w._open_settings
    assert w.balloons.count(("下载目录不可用", text)) == 1
    assert f"{S.ROOT_WAIT}（2 个任务）" in w.sched.gate_text()
    assert_never_a_platform_problem(w)
    for u in (WEIBO, BILI):
        assert_subscription_clean(w, u)
    assert {t.id for t in tasks} <= w._auto_batch
    _SLEEP(1.2)
    assert pump(lambda: all(t.local_wait == "root" for t in tasks), 2)
    assert all(workers.count(t.id) == 0 for t in tasks) and not [t for t in tasks if t.status == S.FAILED]
    assert len(notes(w, "local:root")) == 1 and drive.asked >= 2, "looked at again, announced once"

    # the drive is back: they run
    drive.there = True
    assert pump(lambda: all(t.status == S.DONE for t in tasks), 30), states(tasks)
    assert all(workers.count(t.id) == 1 and t.ok >= 1 and t.retries == 0 for t in tasks), states(tasks)
    assert pump(lambda: not w._batches, 10)
    assert [t for t, _ in w.notified if t.startswith("订阅自动更新完成：2 个订阅")], w.notified
    for u in (WEIBO, BILI):
        assert_subscription_clean(w, u, ran=True)
    assert_never_a_platform_problem(w)
    assert S.ROOT_WAIT not in w.sched.gate_text() and len(notes(w, "local:root")) == 1


def test_l3_the_drive_disappears_while_a_subscription_task_downloads(
        make_win, workers, media, drive, vanish, monkeypatch, og_tmp):
    """The USB drive is unplugged after 2 of the 4 files of a 微博 profile (an automatic batch): the files it can no
    longer write are this machine's problem - the task waits for the drive, they are no failed files of the listing
    (no 「部分失败」, no failed / gaveup marker), the subscription is not failed; the drive is back -> it goes on."""
    serve_weibo(monkeypatch, media)
    w = make_win()
    w.subs.add(WEIBO)
    vanish(after=2)
    before = set(w.sched.tasks)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (1, 0)
    (st,) = queued_tasks(w, before)
    folder = og_tmp / "dl" / "weibo" / "人民日报"
    assert pump(lambda: st.status != S.RUNNING and workers.count(st.id) == 1, 30), states([st])
    assert pump(lambda: st.local_wait == "root" and notes(w, "local:root"), 5), (states([st]), st.logs[-8:])
    assert (st.status, st.message, st.retries, st.error_kind) == (S.QUEUED, S.ROOT_WAIT, 0, "local")
    assert st.interrupted, "it saved files: the next attempt scans everything"
    assert len(list(folder.glob("*.mp4"))) == 2
    m = common.IncompleteMarker(folder).read()
    assert m.get("failed", []) == [] and m.get("kind") not in (common.FAILED, common.GAVEUP), m
    assert not [x for x in st.logs if x[2].startswith("失败: ")], "no failed file of the platform"
    ((text, kw),) = notes(w, "local:root")
    assert text == S.ROOT_NOTICE.format(path=w.s.out_dir) and [a for a, _ in kw["actions"]] == [MT.ACTION_SETTINGS]
    assert_never_a_platform_problem(w)
    assert_subscription_clean(w, WEIBO)
    assert st.id in w._auto_batch and not [t for t, _ in w.notified if t.startswith("订阅自动更新完成")]

    # the drive is back: the task goes on by itself and fetches the rest
    vanish(None)
    assert pump(lambda: st.status == S.DONE, 30), states([st])
    assert len(list(folder.glob("*.mp4"))) == 4 and not common.IncompleteMarker(folder).exists()
    assert st.fail == 0 and workers.count(st.id) == 2
    assert pump(lambda: not w._batches, 10)
    assert_subscription_clean(w, WEIBO, ran=True)
    assert_never_a_platform_problem(w)


def _file_events(buf: io.StringIO) -> list[dict]:
    return [e for e in (parse_line(x) for x in buf.getvalue().splitlines()) if e.get("t") == "file"]


def test_l3_the_downloader_stops_once_when_the_drive_is_gone_and_retries_an_ordinary_write_error(
        media, drive, vanish, og_tmp):
    """MediaDownloader (the scenario above, one level down): a write that fails while the drive is gone is a
    ``LocalError`` ``root`` at once - no retry, the rest of the pool not tried, local fails only.  The control: the
    same error with the drive there is an ordinary failure (retried, a failed file)."""
    spec = TaskSpec(url=WEIBO, platform="weibo", kind="profile", out_dir=str(og_tmp / "dl"),
                    options=TaskOptions(file_workers=1, chunks=1, timeout=5, sleep=0))
    folder = og_tmp / "dl" / "weibo" / "someone"
    buf = io.StringIO()
    em = Emitter(buf)
    dl = base.MediaDownloader(spec, em, media.session())
    vanish(after=1)
    added = 0
    with pytest.raises(LocalError) as ei:
        try:
            for i in range(4):
                dl.add(f"https://cdn.example/v{i}.jpg", folder / f"2026010{i}_V{i}_1.jpg")
                added += 1
        finally:
            dl.wait()
    assert ei.value.local == "root" and str(ei.value).startswith("下载目录不可用：") and "WinError 3" in str(ei.value)
    assert vanish.state["refused"] == 1, "requested once, the rest of the pool not tried"
    assert em.ok == 1 and em.failed == [] and em.local_fail == added - 1 >= 1
    assert all(e.get("local") for e in _file_events(buf) if e["status"] == "fail")
    assert getattr(em.local_error, "local", "") == "root"
    with pytest.raises(LocalError):
        dl.add("https://cdn.example/late.jpg", folder / "late.jpg")      # the task is stopped
    # control: the folder went away, the drive did not -> an ordinary failed file, retried as before
    vanish(after=0, unplug=False)
    buf2 = io.StringIO()
    em2 = Emitter(buf2)
    dl2 = base.MediaDownloader(spec, em2, media.session())
    dl2.add("https://cdn.example/c.jpg", folder / "c.jpg")
    dl2.wait()
    assert em2.fail == 1 and em2.local_fail == 0 and len(em2.failed) == 1 and em2.local_error is None
    assert vanish.state["refused"] == dl2.retries and drive.there


def test_l3_ytdlp_that_cannot_write_on_a_vanished_drive_stops_the_task_as_root(og_tmp, drive):
    from cozone.engines.ytdl_runner import YtdlRunner

    spec = TaskSpec(url="https://www.bilibili.com/video/BV1xx", platform="bilibili", kind="single",
                    out_dir=str(og_tmp / "dl"), options=TaskOptions(file_workers=1, timeout=5, sleep=0))
    tmpl = str(og_tmp / "dl" / "bilibili" / "x" / "%(id)s.%(ext)s")
    err = "ERROR: unable to open for writing: [Errno 2] No such file or directory: 'D:\\\\dl\\\\BV1xx.mp4.part'"

    def runner(unplug: bool):
        buf = io.StringIO()
        yr = YtdlRunner(spec, Emitter(buf), tmpl)

        def extract(url, download=True):
            yr._announce({"id": "BV1xx", "title": "t"})
            drive.there = not unplug
            yr.ydl.params["logger"].error(err)

        yr.ydl.extract_info = extract
        return yr, buf

    yr, buf = runner(unplug=True)
    with pytest.raises(LocalError) as ei:
        yr.download("https://www.bilibili.com/video/BV1xx")
    assert ei.value.local == "root" and str(ei.value).startswith("下载目录不可用：") and yr.fail == 1
    fails = _file_events(buf)
    assert len(fails) == 1 and fails[0]["local"] is True and yr.em.failed == []
    with pytest.raises(LocalError):
        yr.download("https://www.bilibili.com/video/BV2yy")              # the task was stopped: at once
    yr.close()
    # control: the drive is there -> an ordinary failed video, as before
    yr, buf = runner(unplug=False)
    assert yr.download("https://www.bilibili.com/video/BV1xx") is False
    assert yr.fail == 1 and yr.em.local_fail == 0 and len(yr.em.failed) == 1 and yr.em.local_error is None
    yr.close()


# ====================================================================== L4: 保留空间 refuses a big file
def test_l4_a_file_the_reserve_refuses_is_too_big_not_a_disk_with_wrong_numbers_and_go_on_downloads_it(
        make_win, workers, disk, media, monkeypatch, og_tmp):
    """保留空间 2 MB, 3.2 MB free, the newest 抖音 work is 1.6 MB and 100 KB of it are left from an earlier run (the
    app was closed while it downloaded).  The sizes are MB instead of GB: ``DISK_MARGIN`` (保留空间 + 1 GB to end a
    wait) is scaled down with them."""
    monkeypatch.setattr(S, "DISK_MARGIN", 1 * MB)
    serve_douyin(monkeypatch, media, n=2)
    url0 = DYE.video_choice(TDS.aw(0)["video"])["urls"][0]
    big = int(1.6 * MB)
    media.sizes[url0] = big
    disk(free=int(3.2 * MB))
    w = make_win(min_free_gb=2 / 1024)
    target = douyin_file(Path(w.s.out_dir), 0)
    part = target.with_name(target.name + ".part")
    side = part.with_name(part.name + ".json")
    target.parent.mkdir(parents=True)
    body = media.body(url0)
    part.write_bytes(body[:100 * 1024])
    side.write_text(json.dumps({"total": big}), "utf-8")
    w.subs.add(DOUYIN)
    before = set(w.sched.tasks)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (1, 0)
    (st,) = queued_tasks(w, before)
    assert pump(lambda: st.local_wait == "disk" and notes(w, "local:disk"), 30), states([st])

    ((text, kw),) = notes(w, "local:disk")
    assert text == S.DISK_BIG_NOTICE.format(free=TS.gb_text(3.2 * MB), reserve=TS.gb_text(2 * MB)), text
    assert "不准确" not in text and "写不进去" not in text, "nothing was written and the numbers are right"
    assert [a for a, _ in kw["actions"]] == [MT.ACTION_OPEN_DIR, MT.ACTION_CLEANUP, MT.ACTION_GO_ON]
    assert (st.status, st.retries, st.error_kind) == (S.QUEUED, 0, "local")
    assert st.message.startswith(f"{S.DISK_WAIT_PREFIX}剩余 3 MB，下一个文件放不下（保留 2 MB），"), st.message
    assert "写入时磁盘已满" not in st.message
    assert part.read_bytes() == body[:100 * 1024] and side.exists(), "the .part of the earlier run survives"
    assert not target.exists() and workers.specs(st.id)[0].options.min_free_mb == 2
    assert media.ranges(url0) == ["bytes=102400-"], "asked from the resume point, refused before a byte was written"
    assert_never_a_platform_problem(w)
    assert_subscription_clean(w, DOUYIN)
    _SLEEP(1.2)
    assert pump(lambda: st.local_wait == "disk", 2) and workers.count(st.id) == 1, "it waits (no strike yet)"

    # 「仍然继续」 on the notice: it starts again without the 保留空间 check and downloads the file
    go_on = dict(kw["actions"])[MT.ACTION_GO_ON]
    assert go_on() == 1
    assert [t for t, _ in w.notified if t == MT.GO_ON_NOTICE.format(n=1)]
    assert pump(lambda: st.status == S.DONE or (workers.count(st.id) >= 2 and st.local_wait == "disk"), 30)
    assert workers.specs(st.id)[-1].options.min_free_mb == 0, \
        f"「仍然继续」 was undone before the task started: 保留空间 refused the file again ({states([st])})"
    assert pump(lambda: st.status == S.DONE, 30), states([st])
    assert st.spec.options.min_free_mb == 2
    assert target.read_bytes() == body and not part.exists() and not side.exists()
    assert media.ranges(url0) == ["bytes=102400-"] * 2, "resumed from the earlier run's .part"
    assert douyin_file(Path(w.s.out_dir), 1).exists() and st.ok == 2
    assert pump(lambda: not w._batches, 10)
    assert_subscription_clean(w, DOUYIN, ran=True)
    assert_never_a_platform_problem(w)


# ====================================================================== L5: a restart while tasks wait
@pytest.mark.parametrize("gate", ["disk", "root", "net"])
def test_l5_tasks_waiting_at_a_gate_survive_a_restart_and_wait_again_or_go_on(
        make_win, workers, net, disk, media, drive, monkeypatch, og_tmp, gate):
    if gate == "disk":
        disk(free=int(1.2 * GB))
    elif gate == "root":
        drive.there = False
    else:
        net.up = False
    if gate != "net":                                 # (the network one meets the real engines first)
        serve_weibo(monkeypatch, media)
        serve_bilibili(monkeypatch)
    text = {"disk": "等待磁盘空间：剩余 1.2 GB（保留 2 GB）", "root": S.ROOT_WAIT, "net": S.NET_WAIT}[gate]
    runs = 1 if gate == "net" else 0                  # attempts before a task waits: the network gate needs one
    w1 = make_win()
    for u in (WEIBO, BILI):
        w1.subs.add(u)
    assert w1.update_subscriptions(list(w1.subs.items), auto=True) == (2, 0)
    tasks = list(w1.sched.tasks.values())
    ids = sorted(t.id for t in tasks)
    assert pump(lambda: all(t.local_wait == gate for t in tasks) and notes(w1, f"local:{gate}"), 30), states(tasks)
    assert all(t.message == text and workers.count(t.id) == runs for t in tasks), states(tasks)

    # the app quits (its own exit path) and saves them as queued tasks
    w1._shutdown()
    _close(w1)
    saved = {d["spec"]["id"]: d for d in json.loads(tasks_file().read_text("utf-8"))}
    assert sorted(saved) == ids
    for d in saved.values():
        assert (d["status"], d["message"], d["retries"], d.get("local_wait")) == (S.QUEUED, text, 0, gate), d
        assert d["priority"] == S.PRIORITY_AUTO

    # the next start restores them: queued, the gate is runtime only
    w2 = make_win(restore=True)
    assert sorted(w2.sched.tasks) == ids, "no task lost, none duplicated"
    back = list(w2.sched.tasks.values())
    for t in back:
        assert (t.status, t.local_wait, t.message, t.retries) == (S.QUEUED, "", text, 0), states([t])
        assert t.priority == S.PRIORITY_AUTO and t.unfinished
    assert w2.sched.paused, "a visible start keeps restored tasks paused until 继续队列"
    w2._set_paused(False)
    assert pump(lambda: all(t.local_wait == gate for t in back) and notes(w2, f"local:{gate}"), 30), states(back)
    assert all(t.message == text and t.retries == 0 and workers.count(t.id) == 2 * runs for t in back), states(back)
    assert_never_a_platform_problem(w2)

    # the problem is over: every task goes on, once
    if gate == "disk":
        disk(free=50 * GB)
    elif gate == "root":
        drive.there = True
    else:
        serve_weibo(monkeypatch, media)
        serve_bilibili(monkeypatch)
        net.up = True
    assert pump(lambda: all(t.status == S.DONE for t in back), 30), states(back)
    assert sorted(w2.sched.tasks) == ids
    assert all(t.ok >= 1 and t.retries == 0 and workers.count(t.id) == 2 * runs + 1 for t in back), states(back)
    # (no batch to wait for: the window records a run once the task's change event reaches it, a moment after the
    # scheduler thread set the status -- the last one raced the assertion below in a whole-suite run)
    assert pump(lambda: all(w2.subs.find(u).last_run > 0 for u in (WEIBO, BILI)), 10)
    for u in (WEIBO, BILI):
        assert_subscription_clean(w2, u, ran=True)
    assert_never_a_platform_problem(w2)

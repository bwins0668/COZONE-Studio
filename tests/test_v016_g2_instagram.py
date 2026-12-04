"""v0.16 G2 end to end, offline: the real Scheduler (its loop thread, a fake clock) -> the real worker
(``core.worker.run_worker`` in this process, through the scheduler's spawn / feed / events seams) -> the real Instagram
engine -> gallery-dl's own Instagram extractors with their API requests answered by test_v016_g2_reels.FakeIG, or, for
an anonymous task, the real IGClient over HTTP to a fake www.instagram.com on 127.0.0.1.  Shipped defaults: automatic
retries 1, automatic engine updates on, Instagram one task at a time.

* the audit's challenge batch: 4 logged-in profiles whose gallery-dl run is sent to the challenge page -
  before: 11 gallery-dl runs, 22 anonymous requests and a kernel update in 21 s; now at most 1 gallery-dl run per
  profile, 0 anonymous requests, 0 updates, the other logged-in tasks held until 「处理验证」, then they go on
* a soft block (the home page) in the Reels section: files kept, Instagram cools down 30 minutes at once, no other
  Instagram task starts meanwhile
* a logged-in profile whose listing finds nothing: 「登录模式：没有符合条件的新作品」, no anonymous request
* an anonymous profile refused on the first page (the captured field_exception answer): 「匿名访问受限」, at most 2
  requests, never retried, no update, no cooldown
"""
from __future__ import annotations

import json
import queue
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from cozone.core import login_guard, worker
from cozone.core import scheduler as S
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import accounts, base
from cozone.engines import gdl_runner as GDL
from cozone.engines import instagram_engine as IG
from test_v016_g2_reels import FakeIG, _abort, cdn, cookie_file  # noqa: F401  (cdn: the media server fixture)

T0 = 1_800_000_000.0
GRID = ["P00", "P01", "P02"]
REELS = ["R00", "R01"]


# ---------------------------------------------------------------- the worker in this process
class _Pipe:
    def __init__(self, q):
        self.q = q

    def write(self, s):
        for line in s.splitlines():
            self.q.put(line)

    def flush(self):
        pass


class _Proc:
    pid = 0

    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.thread = None

    def poll(self):
        return None if self.thread is not None and self.thread.is_alive() else 0

    def wait(self, timeout=None):
        if self.thread is not None:
            self.thread.join(timeout)
        return 0


class Workers:
    def __init__(self):
        self.runs: list[str] = []
        self.lock = threading.Lock()

    def spawn(self, job=None):
        return _Proc()

    def feed(self, proc, spec):
        mine = TaskSpec.from_json(spec.to_json())
        with self.lock:
            self.runs.append(spec.id)

        def go():
            try:
                worker.run_worker(mine, Emitter(_Pipe(proc.q)))
            finally:
                proc.q.put(None)

        proc.thread = threading.Thread(target=go, daemon=True)
        proc.thread.start()

    @staticmethod
    def events(proc):
        while True:
            line = proc.q.get()
            if line is None:
                return
            yield parse_line(line)

    def count(self, tid) -> int:
        with self.lock:
            return self.runs.count(tid)


def wait_for(pred, timeout: float = 30.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


@pytest.fixture
def env(monkeypatch, og_tmp, fresh_appdata):
    accounts._reset_for_tests()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)
    base.set_ignore_deleted(False)
    w = Workers()
    monkeypatch.setattr(S, "spawn_worker", w.spawn)
    monkeypatch.setattr(S, "feed_spec", w.feed)
    monkeypatch.setattr(S, "iter_events", w.events)
    monkeypatch.setattr(S, "_kill_tree", lambda proc: None)
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    anon: list = []
    monkeypatch.setattr(IG, "make_session", lambda spec, headers=None: anon.append(spec.url) or pytest.fail(
        "an anonymous Instagram request"))
    clock = {"t": T0}
    s = S.Scheduler(lambda: (6, {"instagram": 1}), lambda st: None, auto_retry=lambda: 1)
    s.clock = lambda: clock["t"]
    s.updates = []
    s.check_updates = lambda: True
    s.last_update_time = lambda: 0.0
    s.apply_updates = lambda: s.updates.append(clock["t"]) or {}
    s.notices = []
    s.on_notice = lambda title, text: s.notices.append((title, text))
    cookies = cookie_file(og_tmp)
    yield type("Env", (), {"s": s, "w": w, "anon": anon, "clock": clock, "out": og_tmp, "cookies": cookies})
    s.shutdown()
    accounts._reset_for_tests()


def profile(env, user: str, login: bool = True) -> TaskSpec:
    return TaskSpec(url=f"https://www.instagram.com/{user}/", platform="instagram", kind="profile",
                    out_dir=str(env.out / "dl"), cookies={"file": str(env.cookies)} if login else None,
                    options=TaskOptions(sleep=0, timeout=5, captions=False, file_workers=2, chunks=1,
                                        stop_on_existing=10))


# ====================================================================== the challenge batch
def test_a_challenged_account_stops_at_once_and_goes_on_after_the_verification(env, cdn, monkeypatch):  # noqa: F811
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    ig.raise_at["user_feed"] = _abort("challenge")
    s = env.s
    tasks = [s.add(profile(env, f"acct_{c}")) for c in "abcd"]
    first = tasks[0]
    assert wait_for(lambda: first.status == S.NEED_VERIFY), (first.status, first.message)
    time.sleep(1.2)                                          # (a few scheduler passes)
    assert (first.error_reason, first.retries, first.message) == ("challenge", 0, GDL.IG_CHALLENGE_MSG)
    assert [env.w.count(t.id) for t in tasks] == [1, 0, 0, 0], "at most one gallery-dl run, the others held"
    assert all(t.status == S.QUEUED and t.message == S.VERIFY_GATE for t in tasks[1:])
    assert env.anon == [] and s.updates == [] and s.cooldown_until == {} and s._failures == {}
    assert login_guard.held("instagram")
    # 「处理验证」 in 登录管理: the hold is lifted, the waiting tasks go on (the fake answers again)
    ig.raise_at.clear()
    assert s.release_verify("instagram")
    s.retry(first.id)
    assert wait_for(lambda: all(t.status == S.DONE for t in tasks), 60), [(t.status, t.message) for t in tasks]
    assert env.anon == [] and s.updates == []


# ====================================================================== a soft block
def test_a_soft_block_in_the_reels_section_cools_instagram_down_at_once(env, cdn, monkeypatch):  # noqa: F811
    ig = FakeIG(cdn, GRID, REELS).install(monkeypatch)
    ig.raise_at["user_reels"] = _abort("home")
    s = env.s
    a = s.add(profile(env, "acct_a"))
    assert wait_for(lambda: not a.active), (a.status, a.message)
    assert (a.status, a.incomplete, a.error_reason) == (S.DONE, True, "soft_block"), a.message
    assert a.message.startswith("不完整：完成：新下载 3") and "读取 Reels 时被跳回首页" in a.message
    assert s.cooldown_until["instagram"] == env.clock["t"] + 1800
    assert ig.calls.get("highlights_tray", 0) == 0 and ig.calls.get("reels_media", 0) == 0
    b = s.add(profile(env, "acct_b"))
    time.sleep(1.2)
    assert b.status == S.QUEUED and env.w.count(b.id) == 0 and b.message.startswith("平台限流，等待")
    ig.raise_at.clear()
    env.clock["t"] += 1801
    s.poke()
    assert wait_for(lambda: b.status == S.DONE), (b.status, b.message)
    assert env.anon == [] and s.updates == [] and a.retries == 0


# ====================================================================== a logged-in run that found nothing
def test_a_logged_in_profile_with_nothing_says_so_without_an_anonymous_request(env, cdn, monkeypatch):  # noqa: F811
    FakeIG(cdn, [], [], stories=0, highlights=0).install(monkeypatch)
    s = env.s
    st = s.add(profile(env, "empty_one"))
    assert wait_for(lambda: not st.active), (st.status, st.message)
    assert (st.status, st.message, st.retries) == (S.FAILED, "登录模式：没有符合条件的新作品", 0)
    assert env.anon == [] and s.updates == [] and "登录 Instagram" not in st.message


# ====================================================================== anonymous, refused on the first page
CONN = "xdt_get_owner_to_timeline_media_logged_out"
FIELD = {"errors": [{"message": "A server error field_exception occured. Check server logs for details.",
                     "severity": "ERROR", "path": [CONN, "edges"]}], "extensions": {"is_final": True}}


class FakeInstagramSite:
    """www.instagram.com on 127.0.0.1 as this IP saw it on 2026-11-07: the profile page, and /api/graphql answering
    HTTP 200 with field_exception and no data."""

    def __init__(self):
        self.hits: list[tuple[str, str]] = []
        site = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype):
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                site.hits.append(("GET", self.path))
                user = self.path.strip("/").split("/")[0]
                self._send(200, '<html><script>"LSD",[],{"token":"lsd"}</script><script>{"profile_id":"'
                           + str(1000 + len(user)) + '","is_private":false}</script></html>', "text/html")

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                site.hits.append(("POST", self.path))
                self._send(200, json.dumps(FIELD), "application/json")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.root = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def session(self, spec, headers=None):
        root = self.root

        class Local(requests.Session):
            def request(self, method, url, *a, **k):
                return super().request(method, re.sub(r"^https://www\.instagram\.com", root, str(url)), *a, **k)

        s = Local()
        s.trust_env = False
        return s


def test_an_anonymous_profile_refused_on_the_first_page_is_anon_refused(env, monkeypatch):
    site = FakeInstagramSite()
    try:
        monkeypatch.setattr(IG, "make_session", site.session)
        monkeypatch.setattr(IG.IGClient, "pause", lambda self, base=2.0: None)
        s = env.s
        tasks = [s.add(profile(env, f"anon_{c}", login=False)) for c in "ab"]
        assert wait_for(lambda: not any(t.active for t in tasks)), [(t.status, t.message) for t in tasks]
        for t in tasks:
            assert (t.status, t.error_reason, t.retries) == (S.NEED_LOGIN, "anon_refused", 0), t.message
            assert t.message.startswith("Instagram 在你的网络上拒绝匿名读取 @anon_")
            assert env.w.count(t.id) == 1
        assert len(site.hits) <= 2 * len(tasks), site.hits
        assert s.updates == [] and s.cooldown_until == {} and s._failures == {}
    finally:
        site.srv.shutdown()

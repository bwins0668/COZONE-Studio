"""v0.12 G3 「本机问题不当平台问题」, the network side (offline: every name lookup / proxy connection is stubbed with
monkeypatch, so the suite's network guard never sees an attempt).

* the scheduler's network gate (``_run`` faked, ``_tick`` / ``_finish`` by hand, fake clock): three tasks of one
  platform that fail with NameResolutionError all wait 「网络不可用，等待恢复」 -- no retry used, no automatic update,
  no 「平台多次失败」, announced once; the probe (a name lookup of the platform's host, or a TCP connection to the
  user's own proxy -- never an HTTP request) passes -> they go on; the same task failing that way again right after
  is an ordinary TRANSIENT failure; a slow probe never holds the lock; (review) a task waiting for a proxy the
  settings no longer use (the system proxy was switched off) takes the route configured now and goes on
* the worker turns an engine's TRANSIENT / RATE_LIMITED error that is a network that is down into kind ``local``
  (B站's RiskControl around a failed name lookup, 小红书's 「页面请求失败：ConnectionError…」)
* MediaDownloader with the network down: NetworkDownError after the usual retries, the rest of the pool not tried,
  every such file a local failure; yt-dlp's "getaddrinfo failed"; real gallery-dl on the fake tiktok.com of
  test_incremental_tiktok with blocked name lookups -> NetworkDownError
* (integration) a TRANSIENT failure (「HTTP 0」 / 「请求超时」 of a browser-signed listing) while the network probe
  fails waits at the network gate like a network error; a probe that passes, or no answer at all, keeps it
  TRANSIENT; while a new probe is slow the last answer stands (a slow name server on a dead network: caught from
  the second failure on); that probe never holds the lock and never breaks the end of an attempt.  A gate nobody
  waits at any more is dropped (the next outage is told again); a task of that host still running keeps it (one
  outage, one notice); the end of an outage is told once its last gate is open (``on_local_over``)
(This module drives the real ``net_reachable`` with stubbed sockets: conftest's ``_net_probe_stub`` leaves it alone.)
"""
from __future__ import annotations

import io
import socket
import threading
import time

import pytest

from cozone.core import scheduler as S
from cozone.core import task_state as TS
from cozone.core import worker
from cozone.core.errors import ErrorKind, NetworkDownError, RateLimitedError, TransientError, is_network_down
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base

DNS_MSG = ("ConnectionError: HTTPSConnectionPool(host='weibo.com', port=443): Max retries exceeded (Caused by "
           "NameResolutionError(\"Failed to resolve 'weibo.com' ([Errno 11001] getaddrinfo failed)\"))")
_LOCAL_NAMES = (None, "127.0.0.1", "localhost", "::1", b"127.0.0.1")


def _wait(pred, timeout: float = 10.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


@pytest.fixture
def dns(monkeypatch):
    """``dns(up)``: whether name lookups of real hosts work from now on (loopback names always do).  ``dns.looked``
    lists the hosts looked up, ``dns.delay`` makes every lookup that slow."""
    real = socket.getaddrinfo
    state = {"up": False, "delay": 0.0}
    looked: list = []

    def fake(host, *a, **k):
        if host in _LOCAL_NAMES:
            return real(host, *a, **k)
        looked.append(host)
        if state["delay"]:
            time.sleep(state["delay"])
        if not state["up"]:
            raise socket.gaierror(11001, "getaddrinfo failed")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]

    def set_(up: bool = True, delay: float = 0.0):
        state["up"], state["delay"] = up, delay

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    set_.looked = looked
    set_.state = state
    return set_


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def bare(monkeypatch, fresh_appdata):
    """A Scheduler without its loop thread: ``_tick`` / ``_finish`` by hand, ``_run`` only records."""
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    sched = S.Scheduler(lambda: (8, {"weibo": 8, "bilibili": 8}), lambda st: None, auto_retry=lambda: 2)
    sched.clock = Clock(1_800_000_000.0)
    sched.locals, sched.notices, sched.updates = [], [], []
    sched.on_local = lambda what, text: sched.locals.append((what, text))
    sched.on_notice = lambda title, text: sched.notices.append(text)
    sched.check_updates = lambda: True
    sched.apply_updates = lambda: sched.updates.append(1) or {}
    sched.last_update_time = lambda: 0.0
    sched._probes.ttl = 0.0
    sched.started = started
    yield sched
    sched.shutdown()


def _running(sched, og_tmp, i: int = 0, platform: str = "weibo", proxy: str = "") -> S.TaskState:
    url = f"https://weibo.com/u/{1000 + i}" if platform == "weibo" else f"https://space.bilibili.com/{1000 + i}"
    st = sched.add(TaskSpec(url=url, platform=platform, kind="profile", out_dir=str(og_tmp / "dl"), proxy=proxy))
    st.status = S.RUNNING
    return st


def _tick_started(sched, n: int) -> bool:
    sched._tick()
    return _wait(lambda: len(sched.started) >= n, 5)


# ====================================================================== the scheduler's network gate
def test_tasks_without_network_wait_and_never_count_as_a_platform_failure(bare, og_tmp, dns):
    sched = bare
    dns(up=False)
    tasks = [_running(sched, og_tmp, i) for i in range(3)]          # FAILURE_THRESHOLD tasks, one platform
    for st in tasks:
        sched._finish(st, [DNS_MSG], False)                         # no kind: the text says the network is down
    for st in tasks:
        assert (st.status, st.retries, st.error_kind, st.local_wait) == (S.QUEUED, 0, "local", "net")
        assert st.message == S.NET_WAIT == "网络不可用，等待恢复" and st.not_before == 0.0
    assert sched.updates == [] and sched.notices == [], "no automatic update, no 「平台多次失败」"
    assert sched._failures == {} and sched.cooldown_until == {} and sched.throttle == {}
    assert sched.locals == [("net", "微博的域名解析失败，任务在队列里等待，恢复后自动继续")]
    sched._tick()
    time.sleep(0.2)
    assert sched.started == [] and "weibo.com" in dns.looked, "a name lookup of the platform's host"
    assert "微博 网络不可用，等待恢复（3 个任务）" in sched.gate_text()
    # the name resolves again: they go on (and their next network error is an ordinary failure)
    dns(up=True)
    assert _tick_started(sched, 3) and sorted(sched.started) == sorted(t.id for t in tasks)
    assert all(t.net_probed and t.local_wait == "" for t in tasks) and "网络不可用" not in sched.gate_text()
    assert len(sched.locals) == 1


def test_a_network_error_right_after_the_probe_passed_is_an_ordinary_failure(bare, og_tmp, dns):
    sched = bare
    dns(up=False)
    st = _running(sched, og_tmp)
    sched._finish(st, [DNS_MSG], False)
    dns(up=True)                                                    # the platform's host resolves ...
    assert _tick_started(sched, 1) and st.net_probed
    st.status = S.RUNNING
    sched._finish(st, [DNS_MSG], False)                             # ... but the task still cannot connect
    assert st.status == S.QUEUED and st.retries == 1 and st.local_wait == "" and not st.net_probed
    assert st.message.startswith("失败，") and "自动重试（1/2）" in st.message
    assert any("网络探测正常" in m for _, _, m in st.logs)
    # its next network error (not right after a probe) waits again
    st.status = S.RUNNING
    sched._finish(st, [DNS_MSG], False, kind=ErrorKind.TRANSIENT)
    assert st.status == S.QUEUED and st.local_wait == "net" and st.retries == 1


def test_a_network_that_keeps_dropping_parks_the_released_tasks_again_every_time(bare, og_tmp, dns):
    """(final review lifecycle-1) A network that drops every few minutes: the tasks the gate released ask the probe
    like any task when they fail again - outage after outage they wait (no retry used, never FAILED, no 「平台多次
    失败」, no extractor update), also a 微博 task with an explicit network error and one that started hours after its
    release.  v0.13: also while the release's "up" answer is still cached - one fresh probe decides; only a probe that
    passes while the task cannot connect (a CDN host that never resolves) makes its failure an ordinary one - the
    loop protection."""
    sched = bare
    sched.auto_retry = lambda: 1                                # (the defaults: one automatic retry)
    sched.get_limits = lambda: (8, {"douyin": 8, "weibo": 8})
    dy = [_dy(sched, og_tmp, i) for i in range(3)]               # FAILURE_THRESHOLD tasks of one platform
    wb = _running(sched, og_tmp, 5)
    for outage in range(3):
        dns(up=False)
        for st in dy:
            sched._finish(st, [HTTP_0], False, kind=ErrorKind.TRANSIENT)
        sched._finish(wb, ["连接失败"], False, kind=ErrorKind.LOCAL, local="net")
        for st in dy + [wb]:
            assert (st.status, st.local_wait, st.retries) == (S.QUEUED, "net", 0), (outage, st.message)
        dns(up=True)
        assert _tick_started(sched, 4 * (outage + 1))
        assert all(t.status == S.RUNNING and t.net_probed for t in dy + [wb])
        sched.clock.t += 3 * 3600                                # (the next drop comes hours after the release)
    assert sched.updates == [] and sched.notices == [] and sched._failures == {}
    # v0.13: the release's "up" still cached (30 s) and the network down again: one fresh probe sends them back to
    # the gate (v0.12 failed them once on that stale answer)
    sched._probes.ttl = 30.0
    dns(up=False)
    sched._finish(dy[0], [HTTP_0], False, kind=ErrorKind.TRANSIENT)
    sched._finish(wb, ["连接失败"], False, kind=ErrorKind.LOCAL, local="net")
    for st in (dy[0], wb):
        assert (st.status, st.local_wait, st.retries) == (S.QUEUED, "net", 0), st.message
    # released again; the probe passes and the task still cannot connect -> an ordinary failure (once)
    dns(up=True)
    assert _tick_started(sched, 14) and dy[0].net_probed and wb.net_probed
    sched._finish(dy[0], [HTTP_0], False, kind=ErrorKind.TRANSIENT)
    sched._finish(wb, ["连接失败"], False, kind=ErrorKind.LOCAL, local="net")
    for st in (dy[0], wb):
        assert (st.status, st.local_wait, st.retries) == (S.QUEUED, "", 1), st.message
        assert st.message.startswith("失败，") and not st.net_probed
    assert any("网络探测正常" in m for _, _, m in wb.logs)
    assert sched._failures == {}


def test_an_explicit_local_event_and_other_platforms(bare, og_tmp, dns):
    """The worker's ``local`` field decides (the text need not say it); another platform has its own gate."""
    sched = bare
    dns(up=False)
    a = _running(sched, og_tmp, 0)
    sched._finish(a, ["连接失败"], False, kind=ErrorKind.LOCAL, local="net")
    b = sched.add(TaskSpec(url="https://space.bilibili.com/2", platform="bilibili", kind="profile",
                           out_dir=str(og_tmp / "dl")))
    c = sched.add(TaskSpec(url="https://weibo.com/u/7", platform="weibo", kind="profile", out_dir=str(og_tmp / "dl")))
    sched._tick()
    assert _wait(lambda: b.id in sched.started, 5), "bilibili is not held by weibo's gate"
    assert a.local_wait == "net" and c.local_wait == "net" and c.message == S.NET_WAIT, "same host: same gate"
    assert a.id not in sched.started and c.id not in sched.started


def test_the_probe_is_a_name_lookup_or_a_connection_to_the_users_proxy(monkeypatch, dns):
    assert TS.net_target("bilibili") == ("dns", "www.bilibili.com")
    assert TS.net_target("weibo", "") == ("dns", "weibo.com")
    assert TS.net_target("x", "http://127.0.0.1:7890") == ("proxy", "127.0.0.1", 7890)
    assert TS.net_target("x", "socks5://user:pw@10.1.2.3") == ("proxy", "10.1.2.3", 1080)
    assert TS.net_target("x", "127.0.0.1:1081") == ("proxy", "127.0.0.1", 1081)
    assert TS.net_target("nothing") == () and TS.net_reachable(()) is True
    dns(up=False)
    assert TS.net_reachable(("dns", "weibo.com")) is False
    dns(up=True)
    assert TS.net_reachable(("dns", "weibo.com")) is True
    connects: list = []

    class _Sock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def create_connection(addr, timeout=None):
        connects.append((addr, timeout))
        if addr[1] == 9:
            raise ConnectionRefusedError(10061, "refused")
        return _Sock()

    monkeypatch.setattr(socket, "create_connection", create_connection)
    n = len(dns.looked)
    assert TS.net_reachable(("proxy", "127.0.0.1", 7890)) is True
    assert TS.net_reachable(("proxy", "127.0.0.1", 9)) is False
    assert connects[0] == (("127.0.0.1", 7890), TS.NET_PROBE_TIMEOUT) and len(dns.looked) == n, \
        "through a proxy: only the proxy is asked, never the platform's name"


def test_a_task_through_the_users_proxy_waits_for_the_proxy(bare, og_tmp, dns, monkeypatch):
    sched = bare
    up = {"ok": False}
    asked: list = []

    def create_connection(addr, timeout=None):
        asked.append(addr)
        if not up["ok"]:
            raise ConnectionRefusedError(10061, "refused")
        return socket.socket()                                   # (never connected; closed by the probe)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    st = _running(sched, og_tmp, proxy="http://127.0.0.1:7890")
    sched._finish(st, ["ProxyError: Unable to connect to proxy"], False)
    assert st.local_wait == "net"
    assert sched.locals == [("net", "连不上代理 127.0.0.1:7890，任务在队列里等待，恢复后自动继续")]
    sched._tick()
    time.sleep(0.2)
    assert sched.started == [] and asked and set(asked) == {("127.0.0.1", 7890)} and dns.looked == []
    up["ok"] = True
    assert _tick_started(sched, 1)


def test_a_task_waiting_for_a_proxy_the_settings_no_longer_use_goes_on(bare, og_tmp, dns, monkeypatch):
    """(review) The system proxy was switched off meanwhile (Clash quit and reset it): a task waiting at the gate of
    the proxy it failed through takes the route configured now (``refresh_spec``) instead of waiting for that proxy
    until the next restart -- v0.11 read the route again before each retry."""
    sched = bare
    asked: list = []

    def create_connection(addr, timeout=None):
        asked.append(addr)
        raise ConnectionRefusedError(10061, "refused")

    monkeypatch.setattr(socket, "create_connection", create_connection)
    route = {"proxy": "http://127.0.0.1:7890"}
    refreshed: list = []
    sched.refresh_spec = lambda spec: refreshed.append(spec.id) or setattr(spec, "proxy", route["proxy"])
    st = _running(sched, og_tmp, proxy="http://127.0.0.1:7890")
    sched._finish(st, ["ProxyError: Unable to connect to proxy"], False)
    assert st.local_wait == "net"
    sched._tick()
    time.sleep(0.2)
    assert sched.started == [] and st.local_wait == "net" and refreshed == [st.id], "still the proxy: waiting"
    assert asked and set(asked) == {("127.0.0.1", 7890)}
    sched._probes.ttl = 30.0                                     # the route is read again once per probe TTL
    sched._tick()
    assert refreshed == [st.id]
    sched._probes.ttl = 0.0
    route["proxy"] = ""                                          # Clash quit: the system proxy is off
    dns(up=True)
    assert _tick_started(sched, 1) and st.spec.proxy == "" and st.local_wait == ""


def test_a_slow_network_probe_never_holds_the_lock(bare, og_tmp, dns, monkeypatch):
    sched = bare
    monkeypatch.setattr(S, "PROBE_WAIT", 5.0)                # the pass waits for the whole probe (not just 0.3 s)
    dns(up=False)
    st = _running(sched, og_tmp)
    sched._finish(st, [DNS_MSG], False)
    dns(up=True, delay=1.0)
    t = threading.Thread(target=sched._tick)
    t.start()
    assert _wait(lambda: len(dns.looked) >= 1, 5)
    t0 = time.monotonic()
    sched.snapshot()
    waited = time.monotonic() - t0
    t.join(5)
    assert waited < 0.5, f"snapshot() waited {waited:.2f} s for the network probe"
    # the probe finishes in the background; a later pass picks the answer up
    dns(up=True)
    assert _wait(lambda: (sched._tick() or True) and st.id in sched.started, 5)


# ====================================================================== (integration) TRANSIENT while the probe fails
def _dy(sched, og_tmp, i: int = 0) -> S.TaskState:
    st = sched.add(TaskSpec(url=f"https://www.douyin.com/user/MS4wLjABAAAA{i}", platform="douyin", kind="profile",
                            out_dir=str(og_tmp / "dl")))
    st.status = S.RUNNING
    return st


def test_a_transient_failure_while_the_network_probe_fails_waits_for_the_network(bare, og_tmp, dns):
    """抖音 through the hidden signer / 小红书 logged in say only 「HTTP 0」 / 「请求超时」 when the network drops: the
    probe of the task's gate decides.  Down -> the task waits like a network error (no retry used, never FAILED, no
    「平台多次失败」 / update, announced once); a task the gate just released stays an ordinary TRANSIENT failure."""
    sched = bare
    sched.auto_retry = lambda: 0                                # (TRANSIENT would be final: _platform_failure)
    sched.get_limits = lambda: (8, {"douyin": 8})
    dns(up=False)
    tasks = [_dy(sched, og_tmp, i) for i in range(3)]              # FAILURE_THRESHOLD tasks, one platform
    for st, msg in zip(tasks, ("抖音作品列表请求失败：HTTP 0", "请求超时", "页面加载超时"), strict=True):
        sched._finish(st, [msg], False, kind=ErrorKind.TRANSIENT)
    for st in tasks:
        assert (st.status, st.retries, st.error_kind, st.local_wait) == (S.QUEUED, 0, "local", "net")
        assert st.message == S.NET_WAIT and st.not_before == 0.0
        assert any("失败时网络不可用（抖音的域名解析失败）" in m for _, _, m in st.logs)
    assert "www.douyin.com" in dns.looked, "a name lookup of the platform's host"
    assert sched.updates == [] and sched.notices == [] and sched._failures == {} and sched.cooldown_until == {}
    assert sched.locals == [("net", S.NET_NOTICE.format(what="抖音的域名解析失败"))], "announced once"
    dns(up=True)
    assert _tick_started(sched, 3) and all(t.net_probed for t in tasks)
    # released after a passed probe, and the network drops again: its next failure asks the probe like any task's
    # and waits again (final review lifecycle-1: it used to be an ordinary failure without asking - a network that
    # keeps dropping used up the retries and ended the tasks FAILED as the platform's)
    dns(up=False)
    n = len(dns.looked)
    st = tasks[0]
    st.status = S.RUNNING
    sched._finish(st, ["抖音作品列表请求失败：HTTP 0"], False, kind=ErrorKind.TRANSIENT)
    assert (st.status, st.error_kind, st.local_wait, st.retries) == (S.QUEUED, "local", "net", 0)
    assert len(dns.looked) > n and not st.net_probed
    # a worker the watchdog killed while the network is down waits as well
    w = _dy(sched, og_tmp, 9)
    w.stalled = True
    sched._finish(w, [], False)
    assert (w.status, w.local_wait, w.retries) == (S.QUEUED, "net", 0)


def test_a_transient_failure_with_the_network_up_is_retried_as_before(bare, og_tmp, dns):
    sched = bare
    dns(up=True)
    st = _dy(sched, og_tmp)
    sched._finish(st, ["抖音作品列表请求失败：HTTP 0"], False, kind=ErrorKind.TRANSIENT)
    assert (st.status, st.retries, st.local_wait, st.error_kind) == (S.QUEUED, 1, "", "")
    assert st.message.startswith("失败，") and "www.douyin.com" in dns.looked and sched.locals == []
    # a probe that does not answer in time is unknown: TRANSIENT as well
    sched._probes.ttl = 30.0
    sched._probes.forget(("net", ("dns", "www.douyin.com")))
    dns(up=False, delay=0.5)
    st.status = S.RUNNING
    t0 = time.monotonic()
    sched._finish(st, ["请求超时"], False, kind=ErrorKind.TRANSIENT)
    assert time.monotonic() - t0 < S.PROBE_WAIT + 0.4, "the attempt waits PROBE_WAIT at most for the probe"
    assert (st.status, st.retries, st.local_wait) == (S.QUEUED, 2, "") and sched.locals == []
    assert _wait(lambda: sched._probes.peek(("net", ("dns", "www.douyin.com"))) is False, 5), "(it goes on)"
    # ... and its late answer is what the next failure goes by (cached)
    st.status = S.RUNNING
    sched._finish(st, ["请求超时"], False, kind=ErrorKind.TRANSIENT)
    assert (st.status, st.local_wait, st.retries) == (S.QUEUED, "net", 2)


def test_without_an_answer_in_time_a_closed_gate_decides(bare, og_tmp, dns):
    """Another task of the host waits for the network already (its gate is closed) and the probe after this TRANSIENT
    failure does not answer in time (a slow name server; the parked task just made the gate look again): it waits at
    that gate too -- the same outage, not announced again."""
    sched = bare
    dns(up=False)
    a = _dy(sched, og_tmp, 0)
    sched._finish(a, [DNS_MSG], False)                           # a network error: the gate closes
    assert a.local_wait == "net" and len(sched.locals) == 1
    dns(up=False, delay=1.0)
    b = _dy(sched, og_tmp, 1)
    sched._finish(b, ["抖音作品列表请求失败：HTTP 0"], False, kind=ErrorKind.TRANSIENT)
    assert (b.status, b.local_wait, b.retries) == (S.QUEUED, "net", 0) and len(sched.locals) == 1
    assert _wait(lambda: sched._probes.peek(("net", ("dns", "www.douyin.com"))) is False, 5), "(the probe ends)"


HTTP_0 = "抖音作品列表请求失败：HTTP 0"


def test_a_slow_name_server_on_a_dead_network_is_caught_from_the_second_failure_on(bare, og_tmp, dns, monkeypatch):
    """(review) A slow name server on a dead network says "down" only after seconds, and every later failure of the
    outage comes later than the cache's TTL after that answer (real life: 30 s TTL, a retry 20 s later that fails after
    a slow run).  The first failure gets no answer in time: TRANSIENT, one retry used.  From then on the last answer
    ("down") stands while the new probe is slow: the tasks wait -- none FAILED, no 「平台多次失败」, no update (an
    answer older than the TTL used to count as unknown: all of them failed as the platform's)."""
    sched = bare
    sched.auto_retry = lambda: 1
    monkeypatch.setattr(S, "PROBE_WAIT", 0.05)
    sched._probes.ttl = 0.1                                      # (stands for PROBE_TTL)
    dns(up=False, delay=0.15)                                    # (a name lookup that fails slowly)
    key = ("net", ("dns", "www.douyin.com"))

    def fail(st) -> None:
        sched._finish(st, [HTTP_0], False, kind=ErrorKind.TRANSIENT)
        assert _wait(lambda: sched._probes.peek(key) is False, 5)   # (its probe answers later: "down")
        time.sleep(0.2)                                          # (older than the TTL by the next failure)

    tasks = [_dy(sched, og_tmp, i) for i in range(3)]
    for st in tasks:                                             # one after another
        fail(st)
    sched.clock.t += 3600                                        # the retries are due: what starts fails the same way
    sched._tick()
    for st in [t for t in tasks if t.status == S.RUNNING]:
        fail(st)
    sched._tick()
    assert [t.status for t in tasks] == [S.QUEUED] * 3 and [t.retries for t in tasks] == [1, 0, 0], \
        [(t.status, t.retries, t.message) for t in tasks]
    assert all(t.local_wait == "net" and t.message == S.NET_WAIT for t in tasks)
    assert sched.updates == [] and sched.notices == [] and sched._failures == {}
    assert [w for w, _ in sched.locals] == ["net"], "one outage, one notice"


def test_an_old_down_answer_stands_while_the_new_probe_is_slow(bare, og_tmp, dns):
    """The last answer said "down" (longer ago than the TTL) and the new probe does not answer in time: the task waits
    at the gate -- the gate then looks again at once (the parked task made it forget that answer): an outage that is
    over lets it go on in the next passes."""
    sched = bare
    sched._probes.ttl = 0.3
    key = ("net", ("dns", "www.douyin.com"))
    sched._probes.put(key, False)                                # an earlier outage ...
    time.sleep(0.4)                                              # ... older than the TTL
    dns(up=True, delay=0.5)                                      # the network is back, the name server is slow
    st = _dy(sched, og_tmp)
    sched._finish(st, ["请求超时"], False, kind=ErrorKind.TRANSIENT)
    assert (st.status, st.local_wait, st.retries) == (S.QUEUED, "net", 0) and len(sched.locals) == 1
    assert _wait(lambda: (sched._tick() or True) and st.id in sched.started, 5), "the gate's own probe passes"
    assert st.net_probed and st.local_wait == "" and len(sched.locals) == 1


def test_the_network_check_never_breaks_the_end_of_an_attempt(bare, og_tmp, dns, monkeypatch):
    """(review) The check after a TRANSIENT failure runs in the task's thread right before its outcome is decided: if it
    raised (no thread for the probe …), the task would stay RUNNING for good.  It counts as unknown instead."""
    sched = bare

    def broken(*a, **k):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(sched._probes, "get", broken)
    st = _dy(sched, og_tmp)
    sched._finish(st, [HTTP_0], False, kind=ErrorKind.TRANSIENT)
    assert (st.status, st.retries, st.local_wait) == (S.QUEUED, 1, "") and st.message.startswith("失败，")


def test_a_slow_probe_after_a_transient_failure_never_holds_the_lock(bare, og_tmp, dns, monkeypatch):
    sched = bare
    monkeypatch.setattr(S, "PROBE_WAIT", 5.0)                # the attempt waits for the whole probe (not just 0.3 s)
    dns(up=False, delay=1.0)
    st = _dy(sched, og_tmp)
    t = threading.Thread(target=sched._finish, args=(st, ["HTTP 0"], False), kwargs={"kind": ErrorKind.TRANSIENT})
    t.start()
    assert _wait(lambda: "www.douyin.com" in dns.looked, 5)
    t0 = time.monotonic()
    sched.snapshot()
    waited = time.monotonic() - t0
    t.join(5)
    assert waited < 0.5, f"snapshot() waited {waited:.2f} s for the network probe of a failed attempt"
    assert st.status == S.QUEUED and st.local_wait == "net"


# ====================================================================== (integration) a gate nobody waits at
def test_a_gate_nobody_waits_at_is_dropped_and_a_later_outage_is_announced_again(bare, og_tmp, dns):
    """The tasks waiting for the network were all cancelled (or paused): the gate and its announcement go, so the
    next outage on the same host is told again (it used to park silently)."""
    sched = bare
    dns(up=False)
    nk = ("dns", "weibo.com")
    a = _running(sched, og_tmp, 0)
    sched._finish(a, [DNS_MSG], False)
    assert a.local_wait == "net" and len(sched.locals) == 1
    sched._tick()                                                # still waiting: kept
    assert nk in sched._net_holds and ("net", nk) in sched._announced
    sched.cancel(a.id)
    sched._tick()
    assert sched._net_holds == {} and ("net", nk) not in sched._announced
    b = _running(sched, og_tmp, 1)
    sched._finish(b, [DNS_MSG], False)
    assert b.local_wait == "net" and [w for w, _ in sched.locals] == ["net", "net"], "a new outage is told again"
    # paused waiting tasks wait for nothing: the same
    sched.pause(b.id)
    sched._tick()
    assert sched._net_holds == {} and sched._announced == set()
    sched.resume(b.id)
    assert _tick_started(sched, 1) and b.id in sched.started, "no gate any more: it is tried again"
    sched._finish(b, [DNS_MSG], False)
    assert b.local_wait == "net" and len(sched.locals) == 3


def test_a_task_still_running_keeps_the_gate_and_its_announcement(bare, og_tmp, dns):
    """One outage is announced once: the waiting tasks were cancelled while another task of the same host runs; when
    that one fails the same way it is the same outage."""
    sched = bare
    dns(up=False)
    a = _running(sched, og_tmp, 0)
    r = _running(sched, og_tmp, 1)                               # running meanwhile
    sched._finish(a, [DNS_MSG], False)
    sched.cancel(a.id)
    sched._tick()
    assert ("dns", "weibo.com") in sched._net_holds, "the running task keeps it"
    sched._finish(r, [DNS_MSG], False)
    assert r.local_wait == "net" and len(sched.locals) == 1
    dns(up=True)
    assert _tick_started(sched, 1) and r.id in sched.started and sched._net_holds == {}


def test_the_end_of_an_outage_is_told_once_its_last_gate_is_open(bare, og_tmp, dns):
    """(integration) ``on_local_over``: once no network gate is closed and none is announced -- "back" when the probes
    pass, "idle" when nobody waits any more -- so the GUI drops its notice; never while another gate of the network
    (here: the user's own proxy, nothing listens at 127.0.0.1:9) is still closed."""
    sched = bare
    overs: list = []
    sched.on_local_over = lambda what, how: overs.append((what, how))
    dns(up=False)
    a = _running(sched, og_tmp, 0)
    b = _running(sched, og_tmp, 1, proxy="http://127.0.0.1:9")
    sched._finish(a, [DNS_MSG], False)
    sched._finish(b, ["ProxyError: Unable to connect to proxy"], False, kind=ErrorKind.LOCAL, local="net")
    assert [w for w, _ in sched.locals] == ["net", "net"] and b.local_wait == "net"
    dns(up=True)                                                 # weibo.com resolves again, the proxy is still down
    assert _tick_started(sched, 1) and sched.started == [a.id] and b.local_wait == "net"
    assert overs == [], "the proxy's gate is still closed"
    sched.cancel(b.id)                                           # nobody waits for the proxy any more
    sched._tick()
    assert overs == [("net", "idle")]
    dns(up=False)
    c = _running(sched, og_tmp, 2)
    sched._finish(c, [DNS_MSG], False)
    assert len(sched.locals) == 3 and overs == [("net", "idle")]
    dns(up=True)
    assert _tick_started(sched, 2) and overs == [("net", "idle"), ("net", "back")]
    sched._tick()
    assert overs == [("net", "idle"), ("net", "back")], "once"


# ====================================================================== the worker
@pytest.mark.parametrize("exc", [
    RateLimitedError("B站风控暂时拦截了投稿列表请求（ConnectionError: HTTPSConnectionPool(host='api.bilibili.com', "
                     "port=443): Max retries exceeded (Caused by NameResolutionError(\"Failed to resolve "
                     "'api.bilibili.com' ([Errno 11001] getaddrinfo failed)\"))）：稍后再试"),
    TransientError("小红书页面请求失败：ConnectionError: HTTPSConnectionPool(host='www.xiaohongshu.com', port=443): "
                   "Max retries exceeded (Caused by NameResolutionError(\"Failed to resolve 'www.xiaohongshu.com' "
                   "([Errno 11001] getaddrinfo failed)\"))"),
], ids=["bili-riskcontrol", "xhs-page"])
def test_the_worker_turns_an_engines_network_error_into_local(exc, og_tmp, monkeypatch):
    ev = worker.refined_event(worker.error_event_for(exc), exc)
    assert (ev["kind"], ev["local"], ev["msg"]) == ("local", "net", str(exc))
    import cozone.engines as eng

    class Engine:
        def run(self, spec, em):
            raise exc

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    monkeypatch.setattr(eng, "get_engine", lambda p: Engine())
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url="https://space.bilibili.com/2", platform="bilibili", kind="profile",
                               out_dir=str(og_tmp)), Emitter(buf))
    errs = [e for e in (parse_line(ln) for ln in buf.getvalue().splitlines()) if e.get("t") == "error"]
    assert len(errs) == 1 and (errs[0]["kind"], errs[0]["local"]) == ("local", "net")


@pytest.mark.parametrize("exc", [RateLimitedError("HTTP 412 Precondition Failed"),
                                 TransientError("Read timed out"), TransientError("HTTP 503")])
def test_the_platforms_own_errors_stay_what_they_are(exc):
    ev = worker.error_event_for(exc)
    assert worker.refined_event(ev, exc) is ev and "local" not in ev


# ====================================================================== the downloaders
def test_media_downloader_with_the_network_down(og_tmp, dns, monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    sleeps: list = []
    monkeypatch.setattr(base, "_retry_sleep", lambda attempt, retry_after=None: sleeps.append(attempt))
    dns(up=False)
    buf = io.StringIO()
    em = Emitter(buf)
    spec = TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(file_workers=1, chunks=1, timeout=5, sleep=0))
    dl = base.MediaDownloader(spec, em)
    folder = og_tmp / "weibo" / "someone"
    added = 0
    with pytest.raises(NetworkDownError) as ei:
        try:
            for i in range(4):
                dl.add(f"https://wx1.sinaimg.example/large/{i}.jpg", folder / f"2024010{i}_W{i}_1.jpg")
                added += 1
        finally:
            dl.wait()
    assert is_network_down(str(ei.value)) and str(ei.value).startswith("网络不可用：")
    assert dns.looked.count("wx1.sinaimg.example") == dl.retries, "the usual retries for the first file only"
    fails = [e for e in (parse_line(ln) for ln in buf.getvalue().splitlines()) if e.get("t") == "file"]
    assert len(fails) == added and all(e["status"] == "fail" and e.get("local") for e in fails)
    assert em.failed == [] and isinstance(em.local_error, NetworkDownError)


def test_ytdlp_says_the_network_is_down(og_tmp):
    from cozone.engines.ytdl_runner import YtdlRunner

    em = Emitter(io.StringIO())
    spec = TaskSpec(url="https://www.bilibili.com/video/BV1xx", platform="bilibili", kind="single",
                    out_dir=str(og_tmp), options=TaskOptions(file_workers=1, timeout=5, sleep=0))
    yr = YtdlRunner(spec, em, str(og_tmp / "bilibili" / "x" / "%(id)s.%(ext)s"))
    yr.ydl.extract_info = lambda url, download=True: yr.ydl.params["logger"].error(
        "ERROR: [BiliBili] BV1xx: Unable to download webpage: <urlopen error [Errno 11001] getaddrinfo failed>")
    with pytest.raises(NetworkDownError):
        yr.download("https://www.bilibili.com/video/BV1xx")
    assert em.fail == 0, "nothing was announced: nothing failed"
    yr.close()


def test_gallery_dl_on_the_fake_tiktok_with_name_lookups_blocked(og_tmp, dns, monkeypatch):
    """The same fake tiktok.com the full-disk test uses, but nothing resolves: gallery-dl's own requests fail with
    NameResolutionError -> NetworkDownError (not 「TikTok 请求失败 …」 nor a rate limit)."""
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor import tiktok as gtt

    from tests import test_incremental_tiktok as TIT

    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_cache", {})
    monkeypatch.setattr(gtt.TiktokExtractor, "rehydration_data_app_context_cache", {})
    monkeypatch.setattr(gcommon.Extractor, "sleep", lambda self, *a, **k: None)
    monkeypatch.setattr(gcommon.Extractor, "wait", lambda self, *a, **k: None)
    dns(up=False)
    with pytest.raises(NetworkDownError) as ei:
        TIT.run(og_tmp, incremental=0, dry_run=False)
    assert is_network_down(str(ei.value)) and "风控" not in str(ei.value) and "地区限制" not in str(ei.value)
    assert "www.tiktok.com" in dns.looked
    ev = worker.refined_event(worker.error_event_for(ei.value), ei.value)
    assert (ev["kind"], ev["local"]) == ("local", "net")

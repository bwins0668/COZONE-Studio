"""v0.13 G4: unattended runs - a connection that drops is no platform change, a listing cut by a rate limit cools the
platform down and says so.

* ``errors.is_connection_error``: which final failures are connection-class (dropped / reset / refused / timed out, a
  name lookup, the hidden browser's 「HTTP 0」 / 「请求超时」) and which are not (HTTP statuses, parsing, the watchdog,
  the hidden browser's crash).
* The Wi-Fi drop of the planning scout (plan013_unattended/net_flap.py, scenario W) on the real ``Scheduler._finish`` /
  ``_platform_failure`` with an injected clock and probes: three B站 subscription tasks fail with 「Connection aborted」
  twice, 25 s apart, while the probe says the network is fine - each is retried and then ends FAILED as before, but
  nothing is counted toward 「平台多次失败」, no automatic extractor update starts and no notice pops; the same with an
  error that is no connection error still starts the update.  A task the network gate released that still cannot
  resolve the host ends the same way (getaddrinfo).
* The absorbed cut of the scout (plan013_unattended/absorbed_cut.py) against the ``rate_limited`` event with ``cut``
  through the real ``_run`` / ``_finish``: an Instagram-style run that ends DONE 「不完整」, a G1-style run that ends
  DONE complete and a 抖音 cut all cool the platform for 2 minutes, raise its throttle one level, say
  「平台限流：列表被截断，2 分钟内不再启动 … 的新任务」 on the task line and in the log, and the next task of the
  platform waits for the cooldown; a plain rate-limit wait keeps 「限流等待至…」; an incomplete run without a cut never
  cools.  (Also the 小红书 engine: a crash at the same depth rests, a renderer past its cap, the memory log lines.)
"""
from __future__ import annotations

import io
import threading
import types

import pytest

from cozone.core import login_guard as LG
from cozone.core import scheduler as S
from cozone.core.errors import BROWSER_CRASHED, ErrorKind, is_connection_error
from cozone.core.events import RATE_CUT_WAIT, Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import common
from cozone.engines import xiaohongshu_engine as XE
from cozone.engines.dy_sign import mem_text
from cozone.engines.xhs_browser import Batch
import test_xhs_engine as TE
import test_xhs_profile_browser as TPB
from test_xhs_profile_browser import NAME, FakeLister, card, notes_for, profile

run = TE.run                      # the 小红书 engine-run fixtures of test_xhs_engine / test_xhs_profile_browser
browsed = TPB.browsed
pages = TE.pages

T = 1_800_000_000.0


# ====================================================================== which failures are connection-class
CONN = [
    "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))",
    "HTTPSConnectionPool(host='api.bilibili.com', port=443): Read timed out. (read timeout=30)",
    "[WinError 10054] 远程主机强迫关闭了一个现有的连接。",
    "[WinError 10053] 你的主机中的软件中止了一个已建立的连接。",
    "[WinError 10060] 由于连接方在一段时间后没有正确答复或连接的主机在一段时间后没有反应，连接尝试失败。",
    "HTTPSConnectionPool(host='x.com', port=443): Max retries exceeded with url: / (Caused by NewConnectionError("
    "'<urllib3.connection.HTTPSConnection object>: Failed to establish a new connection: [WinError 10061] "
    "由于目标计算机积极拒绝，无法连接。'))",
    "B站投稿列表请求失败：ConnectionError: ('Connection aborted.', TimeoutError(10060, '连接尝试失败。'))",
    "ConnectionResetError: [Errno 104] Connection reset by peer",
    "Connection refused",
    "HTTPSConnectionPool(host='weibo.com', port=443): Max retries exceeded (Caused by ConnectTimeoutError(None, "
    "'Connection to weibo.com timed out. (connect timeout=30)'))",
    "('Connection broken: IncompleteRead(0 bytes read, 512 more expected)', IncompleteRead(0 bytes read))",
    "SSLError(SSLEOFError(8, 'EOF occurred in violation of protocol (_ssl.c:2427)'))",
    "抖音接口请求失败: HTTP 0 ",
    "抖音接口请求失败: 请求超时",
    # a name lookup (also what a task the network gate released ends with when the probe still passes)
    "网络不可用：ConnectionError: HTTPSConnectionPool(host='api.bilibili.com', port=443): Max retries exceeded "
    "(Caused by NameResolutionError: getaddrinfo failed)",
    "ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed'))",
]
NOT_CONN = [
    "HTTP 500", "HTTP 404", "HTTP 403 Forbidden", "HTTP 01", "HTTP 0x1F", "HTTP Error 429: Too Many Requests",
    "解析失败：接口返回了意外的数据", "KeyError: 'aweme_list'", "接口返回 -352（风控）",
    "抖音页面加载超时（网络或代理问题？）", "页面滚动超过 1200 秒", S.stall_message(), BROWSER_CRASHED,
    "未获取到作品列表（可能是私密账号、登录已过期或触发了风控）",
    "", None,
]


@pytest.mark.parametrize("text", CONN)
def test_connection_class_texts(text):
    assert is_connection_error(text)


@pytest.mark.parametrize("text", NOT_CONN)
def test_texts_that_are_no_connection_failure(text):
    assert not is_connection_error(text)


def _chained() -> Exception:
    try:
        try:
            raise ConnectionRefusedError(10061, "由于目标计算机积极拒绝，无法连接。")
        except ConnectionRefusedError as e:
            raise RuntimeError("请求失败") from e
    except RuntimeError as e:
        return e


@pytest.mark.parametrize("exc, conn", [
    (ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。"), True),
    (TimeoutError("timed out"), True),
    (OSError(10060, "连接尝试失败"), True),
    (_chained(), True),                                   # (the cause is the connection's)
    (ValueError("bad json"), False),
    (KeyError("pics"), False),
    (RuntimeError("HTTP 500"), False),
])
def test_connection_class_exceptions(exc, conn):
    assert is_connection_error(exc) is conn


def test_a_broken_str_is_no_connection_failure():
    class Bad(Exception):
        def __str__(self):
            raise RuntimeError("no text")

    assert is_connection_error(Bad()) is False


# ====================================================================== the Wi-Fi drop (net_flap.py, scenario W)
class _SyncProbes:
    """A probe cache that answers at once (the probes are stubs here)."""

    def __init__(self):
        self.vals: dict = {}

    def get(self, key, fn, wait=None):
        self.vals[key] = v = fn()
        return v

    def put(self, key, value):
        self.vals[key] = value

    def peek(self, key, default=None):
        return self.vals.get(key, default)

    def forget(self, key):
        self.vals.pop(key, None)


@pytest.fixture
def flap(monkeypatch, fresh_appdata):
    """A real Scheduler without its loop or the update's thread (both only recorded), a fake clock, probes that say
    the network is up, a drive that is there."""
    box = types.SimpleNamespace(started=[], notices=[], now=[T], net={"up": True})

    class NoThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None, name=None):
            self.target = target

        def start(self):
            box.started.append(getattr(self.target, "__name__", "?"))

    monkeypatch.setattr(S, "threading", types.SimpleNamespace(
        Thread=NoThread, RLock=threading.RLock, Lock=threading.Lock, Event=threading.Event,
        current_thread=threading.current_thread))
    monkeypatch.setattr(S, "_write_log", lambda st: None)
    monkeypatch.setattr(S, "free_space", lambda p: (500 * S.GB, 1000 * S.GB))
    monkeypatch.setattr(S, "root_available", lambda p: True)
    monkeypatch.setattr(S, "net_reachable", lambda target: box.net["up"])
    monkeypatch.setattr(LG, "all_held", lambda: {})
    made = []

    def make(retries: int = 1):
        s = S.Scheduler(lambda: (6, {"bilibili": 3}), lambda st: None, auto_retry=lambda: retries)
        s.clock = lambda: box.now[0]
        s._probes = _SyncProbes()
        s.on_notice = lambda title, text: box.notices.append((title, text))
        s.check_updates = lambda: True
        s.apply_updates = lambda: {}
        s.last_update_time = lambda: 0.0
        made.append(s)
        return s

    box.make = make
    yield box
    for s in made:
        s.shutdown()


def _running(s, n: int, out_dir: str) -> S.TaskState:
    spec = TaskSpec(url=f"https://space.bilibili.com/{1000 + n}", platform="bilibili", kind="profile",
                    out_dir=out_dir, options=TaskOptions(stop_on_existing=10), id=f"t{n}")
    st = s.add(spec, priority=S.PRIORITY_AUTO)
    st.status = S.RUNNING
    return st


W_ERR = ("B站投稿列表请求失败：ConnectionError: ('Connection aborted.', TimeoutError(10060, '由于连接方在一段时间后没有"
         "正确答复或连接的主机在一段时间后没有反应，连接尝试失败。'))")
OTHER_ERR = "B站投稿列表请求失败：解析失败：接口返回了意外的数据"


def _two_attempts(box, s, tasks, err) -> None:
    for st in tasks:
        s._finish(st, [err], False, kind=ErrorKind.TRANSIENT, completed=True)
    assert [(t.status, t.retries) for t in tasks] == [(S.QUEUED, 1)] * 3, "retried as before"
    assert all(t.message.startswith("失败，20 秒后自动重试（1/1）") for t in tasks)
    box.now[0] += 25
    for st in tasks:
        st.status = S.RUNNING                           # the retry started (nothing waits for the network)
        s._finish(st, [err], False, kind=ErrorKind.TRANSIENT, completed=True)


def test_a_wifi_drop_is_no_platform_change(flap, og_tmp):
    s = flap.make()
    tasks = [_running(s, i, str(og_tmp)) for i in range(3)]
    _two_attempts(flap, s, tasks, W_ERR)
    assert [(t.status, t.message, t.error_kind) for t in tasks] == [(S.FAILED, W_ERR, "transient")] * 3
    assert "_auto_update_and_requeue" not in flap.started, "no automatic extractor update"
    assert flap.notices == [] and s._failures == {}, "nothing counted toward 「平台多次失败」"
    for t in tasks:
        logs = [m for _, _, m in t.logs]
        assert S.CONN_FAIL_NOTE in logs
        assert S.CONN_FAIL_NOTE == "连接失败不算平台改版：不计入「平台多次失败」，不触发内核更新"
        assert S.PLATFORM_FAIL_NOTE not in t.message and not t.auto_updated
    assert s.cooldown_until == {} and s.throttle == {}


def test_the_same_with_another_error_still_starts_the_update(flap, og_tmp):
    s = flap.make()
    tasks = [_running(s, i, str(og_tmp)) for i in range(3)]
    _two_attempts(flap, s, tasks, OTHER_ERR)
    assert flap.started.count("_auto_update_and_requeue") == 1
    assert all(t.auto_updated for t in tasks)
    assert len(s._failures["bilibili"]) == 3
    assert not any(S.CONN_FAIL_NOTE in [m for _, _, m in t.logs] for t in tasks)


def test_an_already_updated_task_failing_on_the_connection_is_no_platform_change(flap, og_tmp):
    """After the automatic update a task that fails again on a dropped connection gets no 「可能是平台改版」."""
    s = flap.make(retries=0)
    st = _running(s, 7, str(og_tmp))
    st.auto_updated = True
    s._finish(st, [W_ERR], False, kind=ErrorKind.TRANSIENT, completed=True)
    assert st.status == S.FAILED and st.message == W_ERR and S.PLATFORM_FAIL_NOTE not in st.message
    assert flap.notices == []
    st2 = _running(s, 8, str(og_tmp))
    st2.auto_updated = True
    s._finish(st2, [OTHER_ERR], False, kind=ErrorKind.TRANSIENT, completed=True)
    assert st2.message.endswith(S.PLATFORM_FAIL_NOTE) and flap.notices[-1][0] == "平台多次失败"


def test_a_host_that_never_resolves_after_the_gate_released_the_task(flap, og_tmp):
    """(net_flap.py, scenario F's end) A task the network gate released fails on the name lookup while the probe still
    passes: an ordinary failure (no loop between the gate and a start) - and no platform change either."""
    s = flap.make()
    st = _running(s, 9, str(og_tmp))
    st.retries, st.net_probed = 1, True                  # its retry is used up; the gate just let it go
    gai = CONN[-2]
    s._finish(st, [gai], False, kind=ErrorKind.LOCAL, local="net", completed=True)
    logs = [m for _, _, m in st.logs]
    assert st.status == S.FAILED and "网络探测正常，但任务仍然连不上：按普通失败处理" in logs
    assert S.CONN_FAIL_NOTE in logs and s._failures == {} and "_auto_update_and_requeue" not in flap.started


class _CachedProbes(_SyncProbes):
    """Like ``ProbeCache`` within its TTL: an answer is reused until it is forgotten."""

    def get(self, key, fn, wait=None):
        if key in self.vals:
            return self.vals[key]
        return super().get(key, fn, wait)


@pytest.mark.parametrize("err, kind, local", [(CONN[-2], ErrorKind.LOCAL, "net"), (W_ERR, ErrorKind.TRANSIENT, "")],
                         ids=["getaddrinfo", "connection aborted"])
def test_a_network_that_drops_again_right_after_the_release_goes_back_to_the_gate(flap, og_tmp, err, kind, local):
    """(net_flap.py, scenario F) The network gate released the task on the probe's "up" (still cached) and the network
    drops again within the probe's TTL: one fresh probe sends it back to the gate - no automatic retry used, no
    platform failure (v0.12: an ordinary failure, then FAILED and counted)."""
    s = flap.make()
    s._probes = _CachedProbes()
    st = _running(s, 9, str(og_tmp))
    gai = CONN[-2]
    flap.net["up"] = False
    s._finish(st, [gai], False, kind=ErrorKind.LOCAL, local="net", completed=True)
    assert (st.status, st.local_wait, st.retries) == (S.QUEUED, "net", 0) and st.message == S.NET_WAIT
    flap.net["up"] = True
    s._local_gates(flap.now[0])                          # the network is back: released, its "up" stays cached
    assert st.local_wait == "" and st.net_probed
    for _ in range(3):                                    # it starts, the network drops again ... (more than once)
        flap.now[0] += 21
        st.status = S.RUNNING
        flap.net["up"] = False
        s._finish(st, [err], False, kind=kind, local=local, completed=True)
        assert (st.status, st.local_wait, st.retries) == (S.QUEUED, "net", 0), "back at the gate, no retry used"
        flap.net["up"] = True
        s._local_gates(flap.now[0])
        assert st.local_wait == "" and st.net_probed
    assert s._failures == {} and "_auto_update_and_requeue" not in flap.started
    # ... and a host that never resolves while the probe passes is an ordinary failure (no loop between gate and start)
    flap.now[0] += 21
    st.status = S.RUNNING
    s._finish(st, [gai], False, kind=ErrorKind.LOCAL, local="net", completed=True)
    assert st.status == S.QUEUED and st.local_wait == "" and st.retries == 1


def test_the_watchdog_and_a_browser_crash_keep_their_own_rules(flap, og_tmp):
    s = flap.make(retries=0)
    crash = _running(s, 11, str(og_tmp))
    s._finish(crash, [f"{BROWSER_CRASHED}（{W_ERR}）"], False, kind=ErrorKind.TRANSIENT, completed=True)
    logs = [m for _, _, m in crash.logs]
    assert "内置浏览器意外退出不算平台改版：不计入「平台多次失败」，不触发内核更新" in logs
    assert S.CONN_FAIL_NOTE not in logs
    stalled = _running(s, 12, str(og_tmp))
    stalled.stalled = True                               # the watchdog killed it: its own text decides
    s._finish(stalled, [W_ERR], False)
    assert stalled.status == S.FAILED and S.CONN_FAIL_NOTE not in [m for _, _, m in stalled.logs]
    assert s._failures and s._failures["bilibili"][-1][2] == stalled.id


# ====================================================================== a listing cut short by a rate limit
class _Proc:
    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def drive(monkeypatch, fresh_appdata):
    """Schedulers without their loop: ``sched.run(st, events)`` drives the real ``_run`` / ``_finish`` over a worker's
    events; ``sched.lines``: the task line after every event."""
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, spec: None)
    monkeypatch.setattr(S, "_write_log", lambda st: None)
    monkeypatch.setattr(LG, "all_held", lambda: {})
    box: dict = {}

    def iter_events(proc):
        yield from box["events"]

    monkeypatch.setattr(S, "iter_events", iter_events)
    made: list = []

    def make():
        s = S.Scheduler(lambda: (4, {}), lambda st: None, auto_retry=lambda: 1)
        s.clock = lambda: T
        s.lines = []
        s.on_change = lambda st: s.lines.append(st.message)

        def attempt(st, events):
            box["events"] = list(events)
            st.status = S.RUNNING
            s._run(st)

        s.run = attempt
        made.append(s)
        return s

    yield make
    for s in made:
        s.shutdown()


def _task(s, root, url: str, platform: str) -> S.TaskState:
    return s.add(TaskSpec(url=url, platform=platform, kind="profile", out_dir=str(root), options=TaskOptions()))


def _cut_event(reason: str) -> dict:
    """The event ``Emitter.rate_cut`` sends (through a real emitter and the worker's line format)."""
    buf = io.StringIO()
    Emitter(buf).rate_cut(reason)
    ev = parse_line(buf.getvalue().strip())
    assert ev == {"t": "rate_limited", "wait": RATE_CUT_WAIT, "msg": reason, "cut": True}
    return ev


def _ok(root, platform: str, name: str, side: bool = False) -> dict:
    ev = {"t": "file", "status": "ok", "path": str(root / platform / "某作者" / name), "msg": ""}
    if side:
        ev["listing"] = False
    return ev


def _cut_text(label: str) -> str:
    return f"平台限流：列表被截断，2 分钟内不再启动 {label} 的新任务"


def _no_wait_words(st, s) -> None:
    texts = [m for _, _, m in st.logs] + s.lines
    assert not any("下载进程等待" in m or "限流等待至" in m for m in texts), texts


@pytest.mark.parametrize("platform, url, label, reason", [
    ("instagram", "https://www.instagram.com/nasa/", "Instagram", "@nasa被限流截断"),
    ("douyin", "https://www.douyin.com/user/MS4wLjABAAAAcut", "抖音", "作品列表被风控截断"),
])
def test_a_cut_listing_ends_incomplete_and_cools_the_platform(drive, og_tmp, platform, url, label, reason):
    """Instagram style (listing_interrupted) and 抖音's risk-control cut: DONE 「不完整」, the platform cools down
    for 2 minutes, its throttle goes up, and the next task of the platform waits."""
    s = drive()
    st = _task(s, og_tmp, url, platform)
    s.run(st, [_ok(og_tmp, platform, "20260101_1_1.jpg"), _cut_event(reason),
               {"t": "done", "ok": 1, "skip": 0, "fail": 0, "incomplete": True}])
    assert st.status == S.DONE and st.incomplete and st.message == "不完整：完成：新下载 1，已存在 0"
    assert s.cooldown_until == {platform: T + RATE_CUT_WAIT} and s.throttle == {platform: 1}
    assert _cut_text(label) in s.lines, "the task line says the listing was cut"
    assert _cut_text(label) in [m for _, _, m in st.logs]
    _no_wait_words(st, s)
    nxt = _task(s, og_tmp, url.replace("nasa", "esa").replace("cut", "cut2"), platform)
    s._tick()
    assert nxt.status == S.QUEUED and nxt.message == "平台限流，等待 120 秒", "the next task waits for the cooldown"


def test_a_cut_of_a_run_that_ends_complete_cools_the_platform_too(drive, og_tmp):
    """G1 style: the 图文 phase is refused after the videos settled - DONE, not 「不完整」, still a cooldown and a
    raised throttle (and one clean task toward its step down, as for a plain rate-limit wait)."""
    s = drive()
    st = _task(s, og_tmp, "https://space.bilibili.com/2", "bilibili")
    s.run(st, [_ok(og_tmp, "bilibili", "20260101_BV1x_1.mp4"), _cut_event("图文列表被限流截断"),
               _ok(og_tmp, "bilibili", "20260101_1000000000000000001_1.jpg", side=True),
               {"t": "done", "ok": 2, "skip": 0, "fail": 0}])
    assert st.status == S.DONE and not st.incomplete and st.message == "完成：新下载 2，已存在 0"
    assert s.cooldown_until == {"bilibili": T + RATE_CUT_WAIT} and s.throttle == {"bilibili": 1}
    assert s._throttle_ok == {"bilibili": 1}
    assert _cut_text("哔哩哔哩") in s.lines and _cut_text("哔哩哔哩") in [m for _, _, m in st.logs]
    _no_wait_words(st, s)


def test_a_plain_rate_limit_wait_keeps_its_words(drive, og_tmp):
    s = drive()
    st = _task(s, og_tmp, "https://weibo.com/u/2", "weibo")
    s.run(st, [{"t": "rate_limited", "wait": RATE_CUT_WAIT, "msg": "HTTP 429：请求过于频繁"},
               _ok(og_tmp, "weibo", "a.jpg"), {"t": "done", "ok": 1, "skip": 0, "fail": 0}])
    assert any(m.startswith("限流等待至 ") and m.endswith("（HTTP 429：请求过于频繁）") for m in s.lines)
    logs = [m for _, _, m in st.logs]
    assert any(m.startswith("平台限流：下载进程等待 120 秒（至 ") for m in logs)
    assert not any("列表被截断" in m for m in logs + s.lines)
    assert s.cooldown_until == {"weibo": T + RATE_CUT_WAIT} and s.throttle == {"weibo": 1}


@pytest.mark.parametrize("why", ["interrupted", "failed files"])
def test_an_incomplete_run_without_a_cut_never_cools(drive, og_tmp, why):
    """A listing marked incomplete for another reason (an interruption, failed files) is no rate limit."""
    s = drive()
    st = _task(s, og_tmp, "https://www.instagram.com/nasa/", "instagram")
    events = [_ok(og_tmp, "instagram", "a.jpg")]
    if why == "failed files":
        events.append({"t": "file", "status": "fail", "path": str(og_tmp / "instagram" / "某作者" / "b.jpg"),
                       "msg": "HTTPError: 404"})
    s.run(st, events + [{"t": "done", "ok": 1, "skip": 0, "fail": int(why == "failed files"), "incomplete": True}])
    assert st.status == S.DONE and st.incomplete
    assert s.cooldown_until == {} and s.throttle == {} and s.cooldown_text("instagram") == ""


def test_a_cut_that_does_not_extend_a_longer_cooldown_says_it_on_the_task_line_only(drive, og_tmp):
    s = drive()
    s.cooldown_until["instagram"] = T + 600                 # (a RATE_LIMITED failure of another task)
    st = _task(s, og_tmp, "https://www.instagram.com/nasa/", "instagram")
    s.run(st, [_cut_event("@nasa被限流截断"), {"t": "done", "ok": 0, "skip": 1, "fail": 0, "incomplete": True}])
    assert s.cooldown_until == {"instagram": T + 600}
    assert _cut_text("Instagram") in s.lines and _cut_text("Instagram") not in [m for _, _, m in st.logs]


def test_cut_wait_texts():
    assert S._wait_text(120) == "2 分钟" and S._wait_text(90) == "90 秒" and S._wait_text(0.2) == "1 秒"
    assert S.RATE_CUT_TEXT.format(wait=S._wait_text(RATE_CUT_WAIT), platform="微博") == \
        "平台限流：列表被截断，2 分钟内不再启动 微博 的新任务"


# ====================================================================== 小红书: a crash has a depth, memory is logged
def _xhs_lister(*batches, first_mem=None):
    first = Batch(profile=profile(20), cards=[card(i) for i in range(4)], has_more=True, mem=dict(first_mem or {}))
    return FakeLister(first, list(batches))


def test_xhs_a_page_that_crashes_at_the_same_depth_rests(browsed, og_tmp, monkeypatch):
    """The hidden page dies after 8 notes in two forced full scans 7 hours apart: the depth is recorded like the time
    cap's and the folder rests; the next update lists the newest notes only and never scrolls."""
    clock = [T]
    monkeypatch.setattr(common, "clock", lambda: clock[0])
    folder = og_tmp / "xiaohongshu" / NAME
    for hours, forced in ((0, False), (7, True), (7, True)):
        clock[0] += hours * 3600
        lister = _xhs_lister(Batch(cards=[card(i) for i in range(4, 8)], has_more=True),
                             Batch(crashed=True, has_more=False))
        em, err, _ps = browsed(lister, pages(notes=notes_for(8)), stop_on_existing=3)
        assert err is None, err
        warn = em.text("warn")
        assert BROWSER_CRASHED in warn and em.incomplete and lister.next_calls == 2
        assert ("做一次完整扫描" in warn) == forced
    st = common.IncompleteMarker(folder).read()
    assert (st["kind"], st["depth"], st["stuck"]) == ("interrupted", 8, 2) and common._resting(st)
    assert "下次完整扫描" in warn, "the crash names the next full scan"
    clock[0] += 8 * 3600
    lister = _xhs_lister(Batch(cards=[card(i) for i in range(4, 8)], has_more=True))
    em, err, _ps = browsed(lister, pages(notes=notes_for(8)), stop_on_existing=3)
    assert err is None and "每 7 天完整扫描一次" in em.text() and lister.next_calls == 0
    assert common._resting(common.IncompleteMarker(folder).read())


def test_xhs_a_renderer_past_its_cap_ends_the_listing_at_its_depth(browsed, og_tmp):
    lister = _xhs_lister(Batch(cards=[card(i) for i in range(4, 8)], has_more=True, mem={"mb": 2600.0, "cards": 8}),
                         Batch(mem_full=True, has_more=False))
    em, err, _ps = browsed(lister, pages(notes=notes_for(8)))
    assert err is None, err
    msg = XE.MEM_FULL_MSG.format(mb="2560")
    assert msg == "内置浏览器内存超过 2560 MB，本次先停在这里（已下载的保留，下次运行继续补齐）"
    assert em.text("warn").startswith(msg + "（已列出 8 篇 / 共 20 篇）") and em.incomplete
    st = common.IncompleteMarker(og_tmp / "xiaohongshu" / NAME).read()
    assert st["kind"] == "interrupted" and st["reason"] == msg


def test_xhs_the_hidden_page_memory_goes_into_the_task_log(browsed):
    lister = _xhs_lister(Batch(cards=[card(i) for i in range(4, 8)], has_more=False, mem={"mb": 45.4, "cards": 8}),
                         first_mem={"mb": 31.0, "cards": 4})
    em, err, _ps = browsed(lister, pages(notes=notes_for(8)))
    assert err is None, err
    debug = [m for lv, m in em.logs if lv == "debug" and m.startswith("内置浏览器内存")]
    assert debug == [mem_text("小红书", {"mb": 31.0, "cards": 4}), mem_text("小红书", {"mb": 45.4, "cards": 8})]
    assert debug[0] == "内置浏览器内存（小红书）：渲染进程 31 MB，页面卡片 4 个"
    final = [m for lv, m in em.logs if lv == "info" and m.startswith("内置浏览器内存")]
    assert final == ["内置浏览器内存（小红书，列表结束）：渲染进程 45 MB，页面卡片 8 个"]


def test_memory_line_format():
    assert mem_text("抖音", {"mb": 1534.62, "cards": 35}) == "内置浏览器内存（抖音）：渲染进程 1535 MB，页面卡片 35 个"
    assert mem_text("抖音", {"mb": None, "cards": None}) == "内置浏览器内存（抖音）：渲染进程 未知"
    assert mem_text("小红书", {}, final=True) == "内置浏览器内存（小红书，列表结束）：渲染进程 未知"
    assert mem_text("小红书", {"mb": True, "cards": False}) == "内置浏览器内存（小红书）：渲染进程 未知"

"""End-to-end protocol tests for the shared Douyin signing service (engines/dy_service.py)
with a fake browser: no network, no QtWebEngine, APPDATA redirected to a temp dir."""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cozone.engines import dy_service as ds  # noqa: E402


class FakeBrowser:
    instances: list[FakeBrowser] = []

    def __init__(self, proxy, cookiejar, log):
        self.proxy = proxy
        self.cookies = list(cookiejar or [])
        self.has_login_cookie = any(c.name == "sessionid" for c in self.cookies)
        self.ready_url = ""
        self.env = {}
        self.api_timeout = 30.0
        self.calls: list[tuple] = []
        self.closed = False
        FakeBrowser.instances.append(self)

    def open(self, url, timeout=45):
        self.calls.append(("open", url))
        self.env = {"ua": "fake", "url": url}
        self.ready_url = url
        return self.env

    def get_json(self, path, params, timeout=0, retries=3):
        self.calls.append(("get_json", path, dict(params)))
        if path == "/boom":
            raise RuntimeError("抖音接口请求失败: HTTP 500")
        return {"path": path, "params": params, "n": len(self.calls), "中文": "好"}

    def close(self):
        self.closed = True


@pytest.fixture
def appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    for k in ("OG_DY_IDLE", "OG_DY_RELEASE", "OG_DY_RELEASE_MODE"):
        monkeypatch.delenv(k, raising=False)
    FakeBrowser.instances.clear()
    assert not ds.state_file().exists()
    return tmp_path


def _run(svc: ds.DyService) -> threading.Thread:
    svc.start()
    t = threading.Thread(target=svc.serve_forever, daemon=True)
    t.start()
    return t


def test_round_trip_and_shared_browser(appdata):
    svc = ds.DyService(browser_factory=FakeBrowser, idle=60, use_qt=False, tick=0.01)
    t = _run(svc)
    try:
        st = ds.read_state()
        assert st and st["port"] == svc.port and st["token"] == svc.token and st["pid"] == os.getpid()
        assert ds.ping(st["port"], st["token"])["pid"] == os.getpid()

        c1 = ds.DyServiceClient(st, log=print)
        assert c1.service_pid == os.getpid()
        assert c1.ready_url == ""  # nothing opened yet
        env = c1.open("https://www.douyin.com/user/abc")
        assert env["url"] == "https://www.douyin.com/user/abc"
        assert c1.ready_url == "https://www.douyin.com/user/abc"
        d = c1.get_json("/aweme/v1/web/aweme/post/", {"sec_user_id": "abc", "count": "18"})
        assert d["path"] == "/aweme/v1/web/aweme/post/" and d["params"]["count"] == "18" and d["中文"] == "好"
        with pytest.raises(RuntimeError, match="HTTP 500"):
            c1.get_json("/boom", {})
        c1.close()

        # a second "task" with the same profile sees the page already open: no reload needed
        c2 = ds.DyServiceClient(st)
        assert c2.ready_url == "https://www.douyin.com/user/abc"
        assert c2.get_json("/x", {})["path"] == "/x"
        c2.close()
        assert len(FakeBrowser.instances) == 1
        assert [c[0] for c in FakeBrowser.instances[0].calls] == ["open", "get_json", "get_json", "get_json"]
        assert svc.browser is FakeBrowser.instances[0]
    finally:
        svc.stop()
        t.join(5)
    assert not t.is_alive()


def test_warm_browser_serves_other_pages_without_reload(appdata):
    svc = ds.DyService(browser_factory=FakeBrowser, idle=60, use_qt=False, tick=0.01)
    t = _run(svc)
    try:
        st = ds.read_state()
        c = ds.DyServiceClient(st)
        c.open("https://www.douyin.com/user/a")
        c.open("https://www.douyin.com/user/b")            # same site, SDK ready -> no reload
        c.open("https://www.douyin.com/collection/123")
        assert c.ready_url == "https://www.douyin.com/collection/123"
        br = FakeBrowser.instances[0]
        assert [x for x in br.calls if x[0] == "open"] == [("open", "https://www.douyin.com/user/a")]
        assert c.get_json("/aweme/v1/web/mix/aweme/", {"mix_id": "123"})["params"]["mix_id"] == "123"
        c.open("https://www.iesdouyin.com/share/user/x")     # different site -> real open
        assert br.calls[-1] == ("open", "https://www.iesdouyin.com/share/user/x")
    finally:
        svc.stop()
        t.join(5)


def test_ping_is_instant_while_browser_busy(appdata):
    class SlowBrowser(FakeBrowser):
        def open(self, url, timeout=45):
            time.sleep(1.2)
            return super().open(url, timeout)

    svc = ds.DyService(browser_factory=SlowBrowser, idle=60, use_qt=False, tick=0.01)
    t = _run(svc)
    try:
        st = ds.read_state()
        c1 = ds.DyServiceClient(st)
        worker = threading.Thread(target=c1.open, args=("https://www.douyin.com/user/a",), daemon=True)
        worker.start()
        time.sleep(0.3)  # the service is now inside SlowBrowser.open
        t0 = time.monotonic()
        info = ds.ping(st["port"], st["token"], timeout=0.5)
        assert info is not None and info["busy"] is True
        c2 = ds.DyServiceClient(st)  # a second task connecting while the first one loads the page
        assert time.monotonic() - t0 < 0.5
        d = c2.get_json("/x", {})     # queued behind the open, served afterwards
        assert d["path"] == "/x"
        worker.join(5)
        assert c1.ready_url == "https://www.douyin.com/user/a"
        assert len(FakeBrowser.instances) == 1
    finally:
        svc.stop()
        t.join(5)


def test_profile_change_recreates_browser(appdata):
    import http.cookiejar as cj

    svc = ds.DyService(browser_factory=FakeBrowser, idle=60, use_qt=False, tick=0.01)
    t = _run(svc)
    try:
        st = ds.read_state()
        ds.DyServiceClient(st).open("https://www.douyin.com/user/a")
        jar = cj.CookieJar()
        jar.set_cookie(cj.Cookie(0, "sessionid", "abc", None, False, ".douyin.com", True, True, "/", True,
                                 True, None, False, None, None, {}))
        jar.set_cookie(cj.Cookie(0, "other", "x", None, False, ".example.com", True, True, "/", True,
                                 False, None, False, None, None, {}))
        c = ds.DyServiceClient(st, cookiejar=jar)
        assert c.ready_url == ""  # different profile -> the open page does not count
        assert c.has_login_cookie
        c.open("https://www.douyin.com/user/a")
        assert len(FakeBrowser.instances) == 2
        assert FakeBrowser.instances[0].closed
        br = FakeBrowser.instances[1]
        assert [ck.name for ck in br.cookies] == ["sessionid"]  # non-douyin cookies are not sent
        assert br.has_login_cookie
    finally:
        svc.stop()
        t.join(5)


def test_wrong_token_rejected(appdata):
    svc = ds.DyService(browser_factory=FakeBrowser, idle=60, use_qt=False, tick=0.01)
    t = _run(svc)
    try:
        st = ds.read_state()
        with socket.create_connection((ds.HOST, st["port"]), timeout=3) as s:
            r = ds._send_request(s, {"token": "nope", "op": "ping", "args": {}}, 3)
            assert r == {"ok": False, "error": "token 无效", "etype": "PermissionError"}
            assert s.recv(10) == b""  # server closed the connection
        assert ds.ping(st["port"], "nope") is None
        assert ds.ping(st["port"], st["token"]) is not None
        assert svc.browser is None and not FakeBrowser.instances
    finally:
        svc.stop()
        t.join(5)


def test_shutdown_removes_state_file(appdata):
    svc = ds.DyService(browser_factory=FakeBrowser, idle=60, use_qt=False, tick=0.01)
    t = _run(svc)
    assert ds.state_file().exists()
    assert ds.stop_service() is True
    t.join(5)
    assert not t.is_alive()
    assert svc.exit_reason == "shutdown"
    assert not ds.state_file().exists()
    assert ds.stop_service() is False  # nothing running


def test_idle_timeout_exits(appdata):
    svc = ds.DyService(browser_factory=FakeBrowser, idle=0.4, use_qt=False, tick=0.01)
    t = _run(svc)
    st = ds.read_state()
    ds.DyServiceClient(st).open("https://www.douyin.com/user/a")  # activity resets the idle clock
    t0 = time.monotonic()
    t.join(5)
    assert not t.is_alive()
    assert 0.2 < time.monotonic() - t0 < 4
    assert svc.exit_reason == "idle"
    assert FakeBrowser.instances[0].closed
    assert not ds.state_file().exists()
    assert ds.live_state() is None


def test_idle_from_env(appdata, monkeypatch):
    monkeypatch.setenv("OG_DY_IDLE", "20")
    assert ds.DyService(browser_factory=FakeBrowser, use_qt=False).idle == 20.0


def test_stale_state_file_is_ignored(appdata):
    # a json pointing to a dead port: live_state() -> None, stop_service() cleans it up
    ds._write_json_atomic(ds.state_file(), {"port": 1, "token": "t", "pid": 999999, "started": 0})
    assert ds.read_state()["port"] == 1
    assert ds.live_state() is None
    assert ds.stop_service() is False
    assert not ds.state_file().exists()


def test_connect_browser_lite_raises(appdata, monkeypatch):
    monkeypatch.setenv("OG_FORCE_LITE", "1")
    with pytest.raises(ds.BrowserUnavailable):
        ds.connect_browser()


def test_connect_browser_falls_back_when_service_unusable(appdata, monkeypatch):
    """Service cannot be reached/started -> an in-process browser is created instead."""
    monkeypatch.setattr(ds, "browser_available", lambda: True)
    monkeypatch.setattr(ds, "ensure_service", lambda log=None, timeout=0: (_ for _ in ()).throw(RuntimeError("x")))
    import cozone.engines.dy_sign as dy_sign

    created = {}

    class FakeDyBrowser:
        def __init__(self, ua=None, proxy=None, cookiejar=None, log=None):
            created["proxy"] = proxy

    monkeypatch.setattr(dy_sign, "DyBrowser", FakeDyBrowser)
    logs = []
    br = ds.connect_browser(proxy="http://127.0.0.1:1", log=logs.append)
    assert isinstance(br, FakeDyBrowser) and created["proxy"] == "http://127.0.0.1:1"
    assert any("改用本任务内置的浏览器内核" in m for m in logs)


def test_state_file_json_shape(appdata):
    svc = ds.DyService(browser_factory=FakeBrowser, idle=60, use_qt=False, tick=0.01)
    t = _run(svc)
    try:
        raw = json.loads(ds.state_file().read_text("utf-8"))
        assert set(raw) >= {"port", "token", "pid", "started"}
        assert str(ds.state_file()).startswith(str(appdata))
    finally:
        svc.stop()
        t.join(5)


# ---------------------------------------------------------------- v0.8: idle release (memory, docs/dy_service_memory.md)
def _wait_for(cond, timeout=5.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.02)
    return False


class ReleasableBrowser(FakeBrowser):
    def release(self, mode="blank"):
        self.calls.append(("release", mode))
        self.ready_url, self.env = "", {}


def test_defaults_shorter_idle_and_release():
    assert ds.DEFAULT_IDLE == 180.0
    assert 0 < ds.DEFAULT_RELEASE < ds.DEFAULT_IDLE


def test_release_from_env(appdata, monkeypatch):
    monkeypatch.setenv("OG_DY_RELEASE", "7")
    monkeypatch.setenv("OG_DY_RELEASE_MODE", "freeze")
    svc = ds.DyService(browser_factory=FakeBrowser, use_qt=False)
    assert svc.release_after == 7.0 and svc.release_mode == "freeze"
    monkeypatch.setenv("OG_DY_RELEASE_MODE", "bogus")
    assert ds.DyService(browser_factory=FakeBrowser, use_qt=False).release_mode == "close"
    assert ds.DyService(browser_factory=FakeBrowser, use_qt=False, release=0).release_after == 0


def test_idle_release_closes_browser_and_get_json_reopens_the_page(appdata):
    """Idle for ``release`` s: the browser (= the 0.5-1 GB renderer) is closed but the service
    stays; a client that still believes the page is open gets it reloaded transparently."""
    svc = ds.DyService(browser_factory=FakeBrowser, idle=60, use_qt=False, tick=0.01, release=0.3)
    t = _run(svc)
    try:
        st = ds.read_state()
        url = "https://www.douyin.com/user/abc"
        cl = ds.DyServiceClient(st, cookiejar=[_Ck("sessionid", "s1")])
        cl.open(url)
        assert cl.get_json("/aweme/v1/web/aweme/post/", {"n": 1})["n"] == 2
        assert _wait_for(lambda: svc.released)
        first = FakeBrowser.instances[0]
        assert first.closed and svc.browser is None
        info = ds.ping(st["port"], st["token"])
        assert info["released"] is True and info["n_released"] == 1 and info["ready_url"] == ""
        assert t.is_alive() and ds.live_state()            # the service itself keeps running
        # same client, its ready_url is still the page: the service reopens it before signing
        assert cl.ready_url == url
        d = cl.get_json("/aweme/v1/web/aweme/post/", {"n": 2})
        assert len(FakeBrowser.instances) == 2
        second = FakeBrowser.instances[1]
        assert [c[0] for c in second.calls] == ["open", "get_json"] and second.calls[0][1] == url
        assert d["params"] == {"n": 2}
        assert [c.name for c in second.cookies] == ["sessionid"]   # same profile (cookies) restored
        assert svc.released is False
        # a new client sees no ready page -> the engine calls open(), which loads it normally
        assert _wait_for(lambda: svc.released)
        cl2 = ds.DyServiceClient(ds.read_state(), cookiejar=[_Ck("sessionid", "s1")])
        assert cl2.ready_url == ""
    finally:
        svc.stop()
        t.join(5)


def test_release_mode_keeps_browser_and_calls_release(appdata, monkeypatch):
    monkeypatch.setenv("OG_DY_RELEASE_MODE", "blank")
    svc = ds.DyService(browser_factory=ReleasableBrowser, idle=60, use_qt=False, tick=0.01, release=0.2)
    t = _run(svc)
    try:
        cl = ds.DyServiceClient(ds.read_state())
        cl.open("https://www.douyin.com/user/x")
        assert _wait_for(lambda: svc.released)
        br = FakeBrowser.instances[0]
        assert ("release", "blank") in br.calls and not br.closed and svc.browser is br
        cl.get_json("/p", {})
        assert len(FakeBrowser.instances) == 1
        assert [c[0] for c in br.calls][-2:] == ["open", "get_json"]
    finally:
        svc.stop()
        t.join(5)


def test_release_waits_longer_during_a_listing(appdata):
    svc = ds.DyService(browser_factory=FakeBrowser, idle=600, use_qt=False, release=30)
    svc.browser = FakeBrowser(None, None, None)
    assert svc._should_release(31)
    svc._list_cid = "c1"                       # a page-scroll listing is between list_next calls
    assert not svc._should_release(60)
    assert svc._should_release(121)
    svc.released = True
    assert not svc._should_release(1000)       # released once until the next request
    svc.released, svc.release_after = False, 0
    assert not svc._should_release(1000)       # 0 disables the release


def test_no_release_without_a_browser_and_idle_exit_still_wins(appdata):
    svc = ds.DyService(browser_factory=FakeBrowser, idle=0.3, use_qt=False, tick=0.01, release=0.1)
    t = _run(svc)
    t.join(5)
    assert not t.is_alive() and svc.exit_reason == "idle" and svc.n_released == 0


class _Ck:
    def __init__(self, name, value, domain=".douyin.com"):
        self.name, self.value, self.domain, self.path, self.secure = name, value, domain, "/", True


def test_chromium_defaults_and_resource_filter_settings(monkeypatch):
    from cozone.engines import dy_sign

    monkeypatch.delenv("QTWEBENGINE_CHROMIUM_FLAGS", raising=False)
    dy_sign.qt_env_defaults()
    flags = os.environ["QTWEBENGINE_CHROMIUM_FLAGS"]
    assert flags == dy_sign.CHROMIUM_FLAGS and "--disable-gpu" in flags and "--mute-audio" in flags
    assert "--single-process" not in flags
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "--x")
    dy_sign.qt_env_defaults()
    assert os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] == "--x"      # an explicit value wins
    monkeypatch.delenv("OG_DY_BLOCK", raising=False)
    assert dy_sign.blocked_kinds() == set(dy_sign.BLOCK_DEFAULT.split(","))
    monkeypatch.setenv("OG_DY_BLOCK", "none")
    assert dy_sign.blocked_kinds() == set()
    monkeypatch.setenv("OG_DY_BLOCK", " Image , font")
    assert dy_sign.blocked_kinds() == {"image", "font"}
    for raw, size in (("1024x640", (1024, 640)), ("bad", (1440, 900)), ("", (1440, 900))):
        monkeypatch.setenv("OG_DY_VIEW", raw)
        assert dy_sign._view_size() == size
    assert dy_sign._MEDIA_URL.search("https://v26-web.douyinvod.com/abc/video/tos/x.mp4?a=1")
    assert not dy_sign._MEDIA_URL.search("https://www.douyin.com/aweme/v1/web/aweme/post/?count=18")

# ---------------------------------------------------------------- v0.12: a browser whose render process died
class CrashingBrowser(FakeBrowser):
    """Its render process dies on the first ``/crash`` request: ``crashed`` is set (what dy_sign.watch_renderer does)
    and the request raises ``BrowserCrashed``."""

    def get_json(self, path, params, timeout=0, retries=3):
        if path == "/crash":
            self.crashed = "CrashedTerminationStatus 15"
            raise ds.BrowserCrashed()
        return super().get_json(path, params, timeout, retries)

    def list_next(self):
        self.crashed = "KilledTerminationStatus 1"
        raise ds.BrowserCrashed()

    def list_begin(self, url, kind="user", timeout=45):
        self.calls.append(("list_begin", url))
        return {"items": [], "has_more": True}

    def list_end(self):
        self.calls.append(("list_end",))


def test_a_crashed_browser_is_swapped_before_the_next_request(appdata):
    logs: list[str] = []
    svc = ds.DyService(browser_factory=CrashingBrowser, idle=60, use_qt=False, tick=0.01, log=logs.append)
    t = _run(svc)
    try:
        st = ds.read_state()
        url = "https://www.douyin.com/user/abc"
        cl = ds.DyServiceClient(st, cookiejar=[_Ck("sessionid", "s1")])
        cl.open(url)
        with pytest.raises(ds.BrowserCrashed) as ei:                # the client knows what happened
            cl.get_json("/crash", {})
        assert "内置浏览器意外退出" in str(ei.value)
        first = FakeBrowser.instances[0]
        assert _wait_for(lambda: first.closed and svc.browser is None), "dropped between two requests"
        assert ds.ping(st["port"], st["token"])["n_crashed"] == 1
        assert any("页面进程意外退出" in m for m in logs)
        # the same client goes on: a new browser, the page reopened with the same cookies, then signed
        d = cl.get_json("/aweme/v1/web/aweme/post/", {"n": 1})
        assert len(FakeBrowser.instances) == 2 and d["params"] == {"n": 1}
        second = FakeBrowser.instances[1]
        assert [c[0] for c in second.calls] == ["open", "get_json"] and second.calls[0][1] == url
        assert [c.name for c in second.cookies] == ["sessionid"]
        # a scroll session that dies: BrowserCrashed for its owner, the next list_begin gets a new browser
        cl.list_begin(url)
        with pytest.raises(ds.BrowserCrashed):
            cl.list_next()
        assert _wait_for(lambda: svc.browser is None and len(FakeBrowser.instances) == 2)
        cl.list_begin(url)
        assert len(FakeBrowser.instances) == 3 and svc._list_cid == cl._cid
    finally:
        svc.stop()
        t.join(5)


def test_the_service_log_keeps_the_runs_before(appdata, monkeypatch):
    """dy_service.log was opened with "w" at every start: the log of the run that ended badly was gone."""
    from cozone.core.settings import logs_dir

    path = ds._log_file()
    logs_dir().mkdir(parents=True, exist_ok=True)
    for run in range(1, 5):                                   # (each start is a new process: the last log is closed)
        log = ds._service_log()
        log(f"第 {run} 次启动")
        log.close()
    names = sorted(p.name for p in path.parent.glob("dy_service.log*"))
    assert names == ["dy_service.log", "dy_service.log.1", "dy_service.log.2"]
    assert "第 4 次启动" in path.read_text("utf-8")
    assert "第 3 次启动" in (path.parent / "dy_service.log.1").read_text("utf-8")
    assert "第 2 次启动" in (path.parent / "dy_service.log.2").read_text("utf-8")
    # a run that writes a lot starts over (the full log becomes .1)
    monkeypatch.setattr(ds, "LOG_CAP", 200)
    log = ds._service_log()
    for i in range(20):
        log(f"第 {i} 行 " + "x" * 20)
    log.close()
    newest = path.read_text("utf-8") + (path.parent / "dy_service.log.1").read_text("utf-8")
    assert path.stat().st_size <= 300 and "第 19 行" in newest, "never one file past the cap, the last lines kept"


# ---------------------------------------------------------------- v0.13: the page's memory, and its cap
class MemBrowser(FakeBrowser):
    """Every signed request and listing batch reads the page's memory (what ``DyBrowser.memory`` does): ``mbs`` is the
    renderer's private memory per reading, in turn."""

    mbs: list = []

    def _read(self) -> dict:
        self.last_mem = {"mb": MemBrowser.mbs.pop(0) if MemBrowser.mbs else 300.0, "cards": len(self.calls)}
        return self.last_mem

    def get_json(self, path, params, timeout=0, retries=3):
        try:
            return super().get_json(path, params, timeout, retries)
        finally:
            self._read()

    def memory(self):
        return self._read()

    def list_begin(self, url, kind="user", timeout=45):
        self.calls.append(("list_begin", url))
        return {"items": [], "has_more": True, "mem": dict(self._read())}

    def list_next(self):
        self.calls.append(("list_next",))
        return {"items": [], "has_more": False, "mem": dict(self._read())}

    def list_end(self):
        self.calls.append(("list_end",))


def test_memory_readings_go_to_the_service_log_and_to_the_client(appdata):
    from cozone.engines.dy_sign import mem_text

    logs: list[str] = []
    MemBrowser.mbs = [410.0, 455.5, 500.0, 512.0, 530.0]
    svc = ds.DyService(browser_factory=MemBrowser, idle=60, use_qt=False, tick=0.01, log=logs.append)
    t = _run(svc)
    try:
        cl = ds.DyServiceClient(ds.read_state())
        cl.open("https://www.douyin.com/user/abc")
        cl.get_json("/aweme/v1/web/aweme/post/", {"n": 1})
        assert cl.last_mem == {"mb": 410.0, "cards": 2}
        b1 = cl.list_begin("https://www.douyin.com/user/abc")
        b2 = cl.list_next()
        cl.list_end()
        assert (b1["mem"]["mb"], b2["mem"]["mb"]) == (455.5, 500.0), "a batch carries its reading to the engine"
        lines = [m for m in logs if m.startswith("内置浏览器内存")]
        assert lines == [mem_text("抖音", {"mb": 410.0, "cards": 2}), mem_text("抖音", b1["mem"]),
                         mem_text("抖音", b2["mem"]), mem_text("抖音", {"mb": 512.0, "cards": 4}, final=True)]
        assert lines[-1] == "内置浏览器内存（抖音，列表结束）：渲染进程 512 MB，页面卡片 4 个"
        assert svc.n_recycled == 0 and svc.browser is not None
    finally:
        svc.stop()
        t.join(5)


def test_a_page_past_the_memory_cap_is_swapped_between_two_requests(appdata, monkeypatch):
    """A renderer above MEM_CAP_MB is dropped once the request is answered (never inside a scroll session); the next
    request loads the page again in a new browser."""
    monkeypatch.setattr(ds, "MEM_CAP_MB", 1500.0)
    logs: list[str] = []
    MemBrowser.mbs = [900.0, 1600.0, 1700.0, 1800.0, 400.0]
    svc = ds.DyService(browser_factory=MemBrowser, idle=60, use_qt=False, tick=0.01, log=logs.append)
    t = _run(svc)
    try:
        url = "https://www.douyin.com/user/abc"
        cl = ds.DyServiceClient(ds.read_state())
        cl.open(url)
        cl.get_json("/a", {})                                     # 900 MB: kept
        assert svc.n_recycled == 0
        first = FakeBrowser.instances[0]
        cl.list_begin(url)                                        # 1600 MB inside a scroll session: kept
        cl.list_next()                                            # 1700 MB: still the session's page
        assert svc.n_recycled == 0 and svc.browser is first
        cl.list_end()                                             # the final reading (1800 MB) ends the session
        assert _wait_for(lambda: first.closed and svc.browser is None), "swapped between two requests"
        assert svc.n_recycled == 1 and any("超过 1500 MB：换一个新页面" in m for m in logs)
        assert ds.ping(ds.read_state()["port"], ds.read_state()["token"])["n_recycled"] == 1
        d = cl.get_json("/b", {})                                 # a new browser, the page reopened, then signed
        second = FakeBrowser.instances[1]
        assert d["path"] == "/b" and [c[0] for c in second.calls] == ["open", "get_json"]
        assert second.calls[0][1] == url and svc.n_recycled == 1
    finally:
        svc.stop()
        t.join(5)

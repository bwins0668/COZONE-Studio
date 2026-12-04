"""Hardening of the loop-back Douyin signing service (engines/dy_service.py): bounded request
line, connection cap, URL allow-list for ``open`` / ``list_begin`` / absolute ``get_json`` paths,
and ``stop_service`` keeping the state file of a service that did not confirm the shutdown."""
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
    def __init__(self, proxy, cookiejar, log):
        self.ready_url = ""
        self.env = {}
        self.has_login_cookie = False
        self.api_timeout = 30.0
        self.calls = []

    def open(self, url, timeout=45):
        self.calls.append(("open", url))
        self.ready_url, self.env = url, {"url": url}
        return self.env

    def get_json(self, path, params, timeout=0, retries=3):
        self.calls.append(("get_json", path))
        return {"path": path}

    def list_begin(self, url, kind="user", timeout=45):
        self.calls.append(("list_begin", url))
        return {"items": [], "has_more": False}

    def list_next(self):
        return {"items": [], "has_more": False}

    def list_end(self):
        pass

    def close(self):
        pass


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.delenv("OG_DY_IDLE", raising=False)
    s = ds.DyService(browser_factory=FakeBrowser, idle=60, use_qt=False, tick=0.01)
    s.start()
    t = threading.Thread(target=s.serve_forever, daemon=True)
    t.start()
    yield s
    s.stop()
    t.join(5)


def _raw(port, payload: bytes, timeout=3.0) -> dict | None:
    with socket.create_connection((ds.HOST, port), timeout=timeout) as s:
        s.sendall(payload)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf) if buf else None


# ---------------------------------------------------------------- URL allow-list
@pytest.mark.parametrize("url, ok", [
    ("https://www.douyin.com/user/abc", True),
    ("https://www.douyin.com/collection/1", True),
    ("https://www.iesdouyin.com/share/video/1", True),
    ("http://douyin.com/", True),
    ("https://evil.example/", False),
    ("https://notdouyin.com/user/x", False),
    ("https://douyin.com.evil.example/", False),
    ("file:///C:/Windows/win.ini", False),
    ("javascript:alert(1)", False),
    ("", False),
])
def test_url_allowed(url, ok):
    assert ds.url_allowed(url) is ok


def test_open_and_list_begin_refuse_foreign_urls(svc):
    st = ds.read_state()
    c = ds.DyServiceClient(st)
    with pytest.raises(RuntimeError, match="douyin"):
        c.open("https://evil.example/steal")
    with pytest.raises(RuntimeError, match="douyin"):
        c.list_begin("https://evil.example/steal", "user")
    assert svc.browser is None or not any(u == "https://evil.example/steal" for _, u in svc.browser.calls)
    c.open("https://www.douyin.com/user/abc")          # allowed
    assert svc.browser.calls[-1] == ("open", "https://www.douyin.com/user/abc")
    assert c.get_json("/aweme/v1/web/aweme/post/", {})["path"] == "/aweme/v1/web/aweme/post/"
    with pytest.raises(RuntimeError, match="douyin"):
        c.get_json("https://evil.example/x", {})       # absolute path to another host
    assert c.get_json("https://www.douyin.com/aweme/v1/web/x/", {})["path"].endswith("/x/")
    c.close()


# ---------------------------------------------------------------- bounded request line
def test_overlong_request_line_is_refused(svc):
    st = ds.read_state()
    payload = json.dumps({"token": st["token"], "op": "ping", "args": {"pad": "x" * (ds.MAX_REQUEST_BYTES + 10)}}).encode() + b"\n"
    r = _raw(st["port"], payload, timeout=10)
    assert r == {"ok": False, "error": "请求过长", "etype": "ValueError"}
    # the service is still alive and answers a normal ping afterwards
    assert ds.ping(st["port"], st["token"]) is not None


def test_request_without_newline_within_limit_is_refused(svc):
    st = ds.read_state()
    payload = b"{" + b" " * ds.MAX_REQUEST_BYTES       # never terminated
    r = _raw(st["port"], payload, timeout=10)
    assert r is not None and r["ok"] is False
    assert ds.ping(st["port"], st["token"]) is not None


# ---------------------------------------------------------------- connection cap
def test_connection_cap(svc):
    st = ds.read_state()
    socks = []
    try:
        for _ in range(ds.MAX_CONNECTIONS):
            s = socket.create_connection((ds.HOST, st["port"]), timeout=3)
            socks.append(s)
        time.sleep(0.3)                     # let the acceptor hand every socket to a thread
        extra = socket.create_connection((ds.HOST, st["port"]), timeout=3)
        extra.settimeout(3)
        buf = b""
        try:
            while not buf.endswith(b"\n"):
                chunk = extra.recv(65536)
                if not chunk:
                    break
                buf += chunk
        finally:
            extra.close()
        assert buf, "the 9th connection must get an immediate refusal"
        assert json.loads(buf)["etype"] == "TooManyConnections"
        # the capped connections still work
        socks[0].sendall((json.dumps({"token": st["token"], "op": "ping", "args": {}}) + "\n").encode())
        socks[0].settimeout(3)
        assert json.loads(socks[0].recv(65536))["ok"] is True
    finally:
        for s in socks:
            s.close()
    time.sleep(0.3)
    assert ds.ping(st["port"], st["token"]) is not None   # slots were released


# ---------------------------------------------------------------- stop_service / state file
def test_pid_alive():
    assert ds.pid_alive(os.getpid()) is True
    assert ds.pid_alive(0) is False
    assert ds.pid_alive(-1) is False
    assert ds.pid_alive("x") is False
    # a pid that (almost certainly) does not exist
    assert ds.pid_alive(2 ** 22 - 3) is False


def test_stop_service_keeps_state_of_a_live_unconfirmed_service(tmp_path, monkeypatch):
    """A busy service that does not answer the shutdown in time must keep its json (it is still
    running); a stale file whose pid is dead is removed."""
    monkeypatch.setenv("APPDATA", str(tmp_path))
    srv = socket.socket()
    srv.bind((ds.HOST, 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    ds._write_json_atomic(ds.state_file(), {"port": port, "token": "t", "pid": os.getpid(), "started": time.time()})
    # the "service" accepts but never answers -> timeout, pid alive -> file stays
    assert ds.stop_service(timeout=0.5, wait=0.2) is False
    assert ds.state_file().exists()
    srv.close()
    # same file but a dead pid -> removed
    ds._write_json_atomic(ds.state_file(), {"port": port, "token": "t", "pid": 2 ** 22 - 3, "started": time.time()})
    assert ds.stop_service(timeout=0.5, wait=0.2) is False
    assert not ds.state_file().exists()


def test_stop_service_confirmed_removes_state(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.delenv("OG_DY_IDLE", raising=False)
    s = ds.DyService(browser_factory=FakeBrowser, idle=60, use_qt=False, tick=0.01)
    s.start()
    t = threading.Thread(target=s.serve_forever, daemon=True)
    t.start()
    try:
        assert ds.state_file().exists()
        assert ds.stop_service(timeout=3, wait=3) is True
        t.join(5)
        assert not ds.state_file().exists()
    finally:
        s.stop()
        t.join(5)

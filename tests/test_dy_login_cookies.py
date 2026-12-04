"""抖音 login cookies from the file the login helper writes to the requests client and the hidden browser, offline.

The file is written exactly like ``gui/login_dialog.WebLoginBrowser._save`` (Netscape format, session cookies
with expiry 0, dummy values) under a temporary %APPDATA%, found through ``Settings.cookie_spec`` ("auto")
and loaded by ``base.load_cookiejar``.  Checked: ``DyClient.has_login_cookie`` and that its requests session
really sends the session cookies, ``dy_service._cookie_list``, ``DyServiceClient.has_login_cookie`` (with and
without a service), the cookies reaching the service's browser and surviving an idle release, and that a
``get_json`` is never signed with the cookies of another task that switched the shared browser meanwhile.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
import requests

from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, login_cookie_file
from cozone.engines import base
from cozone.engines import dy_service as ds
from cozone.engines import dy_sign

FUTURE = int(time.time()) + 60 * 86400
PAST = int(time.time()) - 86400
POST = "https://www.douyin.com/aweme/v1/web/aweme/post/?count=35"

LOGIN_ROWS = [  # (domain, path, secure, expiry, name, value) -- dummy values; expiry 0 = session cookie
    (".douyin.com", "/", True, 0, "sessionid", "dummy-sessionid"),
    (".douyin.com", "/", True, 0, "sessionid_ss", "dummy-sessionid-ss"),
    (".douyin.com", "/", True, FUTURE, "sid_guard", "dummy-guard"),
    (".douyin.com", "/", False, FUTURE, "ttwid", "dummy-ttwid"),
    (".douyin.com", "/", False, FUTURE, "passport_csrf_token", "dummy-csrf"),
    (".douyin.com", "/", False, 0, "odin_tt", "dummy-odin"),
    ("www.douyin.com", "/", False, 0, "msToken", "dummy-mstoken"),
    ("www.douyin.com", "/", False, FUTURE, "s_v_web_id", "verify_dummy"),
]


def write_cookie_file(path: Path, rows) -> Path:
    """What ``WebLoginBrowser._save`` writes."""
    lines = ["# Netscape HTTP Cookie File", "# Saved by OmniGrab login helper", ""]
    for dom, cpath, secure, exp, name, value in rows:
        sub = "TRUE" if dom.startswith(".") else "FALSE"
        lines.append("\t".join([dom, sub, cpath or "/", "TRUE" if secure else "FALSE", str(max(exp, 0)), name, value]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", "utf-8")
    return path


@pytest.fixture
def appdata(og_tmp, monkeypatch):
    monkeypatch.setenv("APPDATA", str(og_tmp / "appdata"))
    for k in ("OG_DY_IDLE", "OG_DY_RELEASE", "OG_DY_RELEASE_MODE", "OG_DY_RELOAD"):
        monkeypatch.delenv(k, raising=False)
    return og_tmp / "appdata"


def jar_from(og_tmp: Path, rows):
    spec = TaskSpec(url="https://www.douyin.com/user/x", platform="douyin", kind="profile", out_dir=str(og_tmp),
                    cookies={"file": str(write_cookie_file(og_tmp / "c.txt", rows))})
    return base.load_cookiejar(spec)


def sent_cookies(session: requests.Session, url: str = POST) -> dict:
    """The cookies ``session`` would send with a GET of ``url``."""
    header = session.prepare_request(requests.Request("GET", url)).headers.get("Cookie") or ""
    return dict(kv.split("=", 1) for kv in header.split("; ") if "=" in kv)


def offline_service_client(monkeypatch, jar, ping: dict | None = None) -> ds.DyServiceClient:
    """A ``DyServiceClient`` without a service: the transport is stubbed, the ping answers ``ping``."""
    monkeypatch.setattr(ds.DyServiceClient, "_connect", lambda self: None)
    answer = {"pid": 4242, "profile": "another-profile", "ready_url": "", "has_login_cookie": False, **(ping or {})}
    monkeypatch.setattr(ds.DyServiceClient, "_call", lambda self, op, args, timeout, _retry=True: dict(answer))
    return ds.DyServiceClient({"port": 1, "token": "t"}, cookiejar=jar)


# ====================================================================== the file -> the jar -> the clients
def test_login_helper_file_is_found_loaded_and_counts_as_logged_in(appdata, og_tmp, monkeypatch):
    path = write_cookie_file(login_cookie_file("douyin"), LOGIN_ROWS)
    assert path.is_relative_to(appdata)
    spec_cookies = Settings().cookie_spec("douyin")                     # mode "auto": the login helper's file
    assert spec_cookies == {"file": str(path)}
    jar = base.load_cookiejar(TaskSpec(url="https://www.douyin.com/user/x", platform="douyin", kind="profile",
                                       out_dir=str(og_tmp), cookies=spec_cookies))
    assert sorted(c.name for c in jar) == sorted(r[4] for r in LOGIN_ROWS)

    cl = dy_sign.DyClient(cookiejar=jar, visitor_identity=True)
    assert cl.has_login_cookie and not cl.login_expired and not cl.visitor
    # the requests session sends the session cookies too (expiry 0 in the file)
    sent = sent_cookies(cl.s)
    assert sent["sessionid"] == "dummy-sessionid" and sent["sessionid_ss"] == "dummy-sessionid-ss"
    assert sent["odin_tt"] == "dummy-odin" and sent["msToken"] == "dummy-mstoken"
    assert sent["ttwid"] == "dummy-ttwid" and sent["passport_csrf_token"] == "dummy-csrf"
    cl.open("https://www.douyin.com/user/x")                            # the file's ttwid: nothing registered
    assert cl.ttwid == "dummy-ttwid" and cl.ms_token == "dummy-mstoken" and cl.verify_fp == "verify_dummy"
    assert sent_cookies(cl.s)["sessionid"] == "dummy-sessionid"
    # base.load_cookiejar already turned expiry 0 into a session cookie (v0.10, every engine); the client
    # works on its own copies and leaves the caller's jar as it was
    assert {c.name: c.expires for c in jar}["sessionid"] is None

    # what travels to the hidden browser: every douyin cookie, with its domain
    sent_to_browser = {c["name"]: c for c in ds._cookie_list(jar)}
    assert set(sent_to_browser) == {r[4] for r in LOGIN_ROWS}
    assert sent_to_browser["sessionid"] == {"name": "sessionid", "value": "dummy-sessionid", "domain": ".douyin.com",
                                            "path": "/", "secure": True}
    assert sent_to_browser["msToken"]["domain"] == "www.douyin.com"

    sc = offline_service_client(monkeypatch, jar)
    assert sc.has_login_cookie and sc.service_pid == 4242
    assert sc.ready_url == ""                                           # another profile's page is not reused


def test_only_sessionid_ss_counts_as_logged_in(og_tmp, monkeypatch):
    jar = jar_from(og_tmp, [(".douyin.com", "/", True, FUTURE, "sessionid_ss", "only-ss"),
                            (".douyin.com", "/", False, FUTURE, "ttwid", "tt")])
    cl = dy_sign.DyClient(cookiejar=jar)
    assert cl.has_login_cookie and sent_cookies(cl.s)["sessionid_ss"] == "only-ss"
    assert [c["name"] for c in ds._cookie_list(jar)] == ["sessionid_ss", "ttwid"]
    assert offline_service_client(monkeypatch, jar).has_login_cookie


def test_cookies_without_a_login_are_not_logged_in(og_tmp, monkeypatch):
    jar = jar_from(og_tmp, [(".douyin.com", "/", False, FUTURE, "ttwid", "tt"),
                            (".douyin.com", "/", False, FUTURE, "passport_csrf_token", "c"),
                            (".example.com", "/", False, FUTURE, "sessionid", "not-douyin")])
    assert not dy_sign.DyClient(cookiejar=jar).has_login_cookie
    assert [c["name"] for c in ds._cookie_list(jar)] == ["passport_csrf_token", "ttwid"]   # foreign cookie dropped
    assert not offline_service_client(monkeypatch, jar).has_login_cookie
    # the service may still report a logged-in browser for the very same profile
    sc = offline_service_client(monkeypatch, jar, ping={"profile": ds._profile_key(None, ds._cookie_list(jar)),
                                                       "has_login_cookie": True,
                                                       "ready_url": "https://www.douyin.com/user/y"})
    assert sc.has_login_cookie and sc.ready_url == "https://www.douyin.com/user/y"


def test_expired_login_is_only_reported(og_tmp):
    jar = jar_from(og_tmp, [(".douyin.com", "/", True, PAST, "sessionid", "old"),
                            (".douyin.com", "/", True, PAST - 10, "sessionid_ss", "old-ss")])
    cl = dy_sign.DyClient(cookiejar=jar)
    assert cl.has_login_cookie and cl.login_expired and cl.login_expires == PAST
    assert sent_cookies(cl.s)["sessionid"] == "old"                     # still sent: Douyin decides
    # a session cookie (expiry 0) or one valid login cookie: not expired
    for rows in ([(".douyin.com", "/", True, 0, "sessionid", "s")],
                 [(".douyin.com", "/", True, PAST, "sessionid", "s"),
                  (".douyin.com", "/", True, FUTURE, "sessionid_ss", "t")]):
        assert not dy_sign.DyClient(cookiejar=jar_from(og_tmp, rows)).login_expired


def test_plain_cookie_objects_still_work():
    """Jars from other sources (yt-dlp browser cookies, test doubles) may hold non-Cookie objects."""
    ck = type("C", (), {"name": "sessionid", "value": "v", "domain": ".douyin.com", "path": "/", "secure": True,
                        "expires": None})()
    cl = dy_sign.DyClient(cookiejar=[ck])
    assert cl.has_login_cookie and not cl.login_expired and sent_cookies(cl.s)["sessionid"] == "v"


# ====================================================================== through the signing service
class RecordingBrowser:
    instances: list[RecordingBrowser] = []

    def __init__(self, proxy, cookiejar, log):
        self.cookies = {c.name: (c.value, c.domain) for c in (cookiejar or [])}
        self.has_login_cookie = any(n in dy_sign.LOGIN_COOKIES for n in self.cookies)
        self.ready_url, self.env, self.api_timeout = "", {}, 30.0
        self.served: list[tuple[str, bool]] = []
        self.closed = False
        RecordingBrowser.instances.append(self)

    def open(self, url, timeout=45):
        self.ready_url, self.env = url, {"ua": "fake"}
        return self.env

    def get_json(self, path, params, timeout=0, retries=3):
        self.served.append((path, self.has_login_cookie))
        return {"login": self.has_login_cookie}

    def close(self):
        self.closed = True


def start_service(**kw) -> tuple[ds.DyService, threading.Thread]:
    RecordingBrowser.instances.clear()
    svc = ds.DyService(browser_factory=RecordingBrowser, idle=60, use_qt=False, tick=0.01, **kw)
    svc.start()
    t = threading.Thread(target=svc.serve_forever, daemon=True)
    t.start()
    return svc, t


def wait_for(cond, timeout=5.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_login_cookies_reach_the_browser_and_survive_an_idle_release(appdata, og_tmp):
    jar = jar_from(og_tmp, LOGIN_ROWS)
    svc, t = start_service(release=0.3)
    try:
        st = ds.read_state()
        c1 = ds.DyServiceClient(st, cookiejar=jar)
        assert c1.has_login_cookie
        c1.open("https://www.douyin.com/user/a")
        br = RecordingBrowser.instances[0]
        assert br.has_login_cookie and br.cookies["sessionid"] == ("dummy-sessionid", ".douyin.com")
        assert br.cookies["msToken"] == ("dummy-mstoken", "www.douyin.com") and len(br.cookies) == len(LOGIN_ROWS)
        assert ds.ping(st["port"], st["token"])["has_login_cookie"] is True
        assert c1.get_json("/aweme/v1/web/aweme/post/", {}) == {"login": True}

        assert wait_for(lambda: svc.released)                          # idle: the browser is closed
        assert br.closed and ds.ping(st["port"], st["token"])["has_login_cookie"] is False
        c2 = ds.DyServiceClient(st, cookiejar=jar)                     # the next task with the same login
        assert c2.has_login_cookie and c2.ready_url == ""               # -> it opens the page itself
        assert c1.get_json("/aweme/v1/web/aweme/post/", {}) == {"login": True}   # reopened with the cookies
        again = RecordingBrowser.instances[-1]
        assert again is not br and again.has_login_cookie and again.cookies == br.cookies
    finally:
        svc.stop()
        t.join(5)


def test_get_json_is_never_signed_with_another_tasks_cookies(appdata, og_tmp):
    """A logged-in task and an anonymous one share the service: whoever switched the browser last, each
    request is signed by a browser with the requesting task's own cookies."""
    jar = jar_from(og_tmp, LOGIN_ROWS)
    svc, t = start_service()
    try:
        st = ds.read_state()
        logged = ds.DyServiceClient(st, cookiejar=jar)
        anon = ds.DyServiceClient(st)
        logged.open("https://www.douyin.com/user/a")
        anon.open("https://www.douyin.com/user/b")                     # switches the browser to no cookies
        assert not svc.browser.has_login_cookie
        assert logged.get_json("/aweme/v1/web/aweme/post/", {"n": 1}) == {"login": True}
        assert svc.browser.has_login_cookie and logged.has_login_cookie
        assert anon.get_json("/aweme/v1/web/aweme/post/", {"n": 2}) == {"login": False}
        assert logged.get_json("/aweme/v1/web/aweme/post/", {"n": 3}) == {"login": True}
        served = [s for b in RecordingBrowser.instances for s in b.served]
        assert served == [("/aweme/v1/web/aweme/post/", True), ("/aweme/v1/web/aweme/post/", False),
                          ("/aweme/v1/web/aweme/post/", True)]
        assert len(RecordingBrowser.instances) == 5                    # login, anon, login, anon, login
        # an older client (no profile key in its request) is served as before
        r = ds.ping(st["port"], st["token"])
        assert r["has_login_cookie"] is True
        raw = anon._call("get_json", {"path": "/x", "params": {}}, 10)
        assert raw == {"data": {"login": True}}
    finally:
        svc.stop()
        t.join(5)


def test_logged_in_client_never_replaces_the_users_ttwid(og_tmp, monkeypatch):
    """Empty answers make an anonymous client register a new ttwid; next to a login that would look like a new
    device for the same account, so a logged-in client only renews msToken (v0.10)."""
    cl = dy_sign.DyClient(cookiejar=jar_from(og_tmp, LOGIN_ROWS))
    registered = []
    monkeypatch.setattr(dy_sign.ab, "register_ttwid", lambda *a, **k: registered.append(1) or "new-ttwid")
    monkeypatch.setattr(dy_sign.time, "sleep", lambda s: None)

    class Empty:
        status_code, text = 200, ""

    monkeypatch.setattr(cl.s, "get", lambda *a, **k: Empty())
    assert cl.get_json("/aweme/v1/web/aweme/post/", {}) == {}
    assert registered == [] and cl.ttwid == "dummy-ttwid" and sent_cookies(cl.s)["ttwid"] == "dummy-ttwid"
    # an anonymous client still renews its ttwid: its first one (it has none) + a fresh one after the second
    # empty answer (attempt >= 2); the last of the three attempts gives up without another
    anon = dy_sign.DyClient()
    monkeypatch.setattr(anon.s, "get", lambda *a, **k: Empty())
    assert not anon.has_login_cookie and anon.get_json("/aweme/v1/web/aweme/post/", {}) == {}
    assert len(registered) == 2 and anon.ttwid == "new-ttwid"

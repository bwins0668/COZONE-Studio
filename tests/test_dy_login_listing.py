"""抖音 homepage listing with the user's login (the login helper's cookies -> every work), offline.

``DouyinEngine.run`` runs end to end on the real cookie path: a cookies file written like
``gui/login_dialog.WebLoginBrowser._save`` -> ``base.load_cookiejar`` -> the real ``DyClient`` (its network
replaced) -> ``DyServiceClient`` -> an in-process ``DyService`` whose hidden "browser" is a script of API
pages (``/aweme/v1/web/aweme/post/``) and page-scroll batches.  No network, no QtWebEngine, no real login.

Covered: 120 works over 4 pages of 35/35/35/15 (cursor, count, pause between pages, complete listing), the
stop rules while logged in, the messages when the login stops working (later page refused, login wall,
slider), the anonymous wording, the anonymous-limit marker that makes the first logged-in run scan
everything, the longer scroll budget while logged in, and the service timers during a long scroll session.
v0.11: a slider while logged in is NeedVerify (the scheduler holds 抖音), a login that stops working half-way
also sends a need_login error event, 「登录账号：<昵称>」, a random pause on top of the interval between logged-in
pages, structure-only samples of the logged-in pages, and two logged-in tasks that queue for the page scroll
instead of taking it over.
v0.13: the risk-control cut and the logged-in refusal send rate_cut (the scheduler cools 抖音 down), nothing else
does; a page that crashes at the same depth in two rounds rests; the hidden page's memory goes into the task log.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from cozone.core.errors import NeedVerifyError, RateLimitedError
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, capture
from cozone.engines import douyin_engine as de
from cozone.engines import dy_service as ds
from cozone.engines import dy_sign
from cozone.engines.base import NeedLogin
from cozone.engines.common import CAP, INCOMPLETE_FILE, IncompleteMarker, run_range
from cozone.engines.dy_sign import CAPTCHA_MSG, ArgusBlocked, CaptchaRequired

SEC = "MS4wLjABAAAAlogintest"
NICK = "登录测试"
ME = "我的抖音小号"
DAY = 86400
T0 = 1_800_000_000
FUTURE = int(time.time()) + 60 * DAY
PAST = int(time.time()) - 3 * DAY

# (domain, path, secure, expiry, name, value): what the login helper exports for douyin.com (dummy values);
# session cookies are written with expiry 0
LOGIN_ROWS = [
    (".douyin.com", "/", True, 0, "sessionid", "dummy-sessionid"),
    (".douyin.com", "/", True, 0, "sessionid_ss", "dummy-sessionid-ss"),
    (".douyin.com", "/", True, FUTURE, "sid_tt", "dummy-sid-tt"),
    (".douyin.com", "/", True, FUTURE, "uid_tt", "dummy-uid-tt"),
    (".douyin.com", "/", False, FUTURE, "ttwid", "dummy-ttwid"),
    (".douyin.com", "/", False, FUTURE, "passport_csrf_token", "dummy-csrf"),
    ("www.douyin.com", "/", False, 0, "msToken", "dummy-mstoken"),
    ("www.douyin.com", "/", False, FUTURE, "s_v_web_id", "verify_dummy"),
]


def write_cookie_file(path: Path, rows=None) -> Path:
    """A Netscape cookies file exactly as ``WebLoginBrowser._save`` writes it."""
    lines = ["# Netscape HTTP Cookie File", "# Saved by OmniGrab login helper", ""]
    for dom, cpath, secure, exp, name, value in (LOGIN_ROWS if rows is None else rows):
        sub = "TRUE" if dom.startswith(".") else "FALSE"
        lines.append("\t".join([dom, sub, cpath or "/", "TRUE" if secure else "FALSE", str(max(exp, 0)), name, value]))
    path.write_text("\n".join(lines) + "\n", "utf-8")
    return path


# ---------------------------------------------------------------- works / pages
def aw(i: int) -> dict:
    """Work ``i`` (0 = newest): one day older per step."""
    return {"aweme_id": str(7_000_000 + i), "create_time": T0 - i * DAY,
            "author": {"nickname": NICK, "sec_uid": SEC}, "desc": f"work {i}",
            "video": {"play_addr": {"url_list": [f"https://cdn.example/{i}.mp4"]}}}


def name(i: int) -> str:
    return f"{de._date(aw(i))}_{7_000_000 + i}_1.mp4"


def names(rng) -> list[str]:
    return [name(i) for i in rng]


def api_pages(*sizes: int, last_has_more: int = 0) -> list[dict]:
    """Consecutive ``aweme/post`` pages of the given sizes (``max_cursor`` = the last work's time in ms)."""
    out, i = [], 0
    for k, n in enumerate(sizes):
        i += n
        out.append({"status_code": 0, "aweme_list": [aw(j) for j in range(i - n, i)],
                    "has_more": 1 if k < len(sizes) - 1 else last_has_more,
                    "max_cursor": (T0 - (i - 1) * DAY) * 1000})
    return out


def batch(rng, has_more=True, **flags) -> dict:
    return {"items": [aw(i) for i in rng], "has_more": has_more, **flags}


IDLE = {"items": [], "has_more": False, "idle": True}


# ---------------------------------------------------------------- the hidden browser inside the service
class Script:
    """What the hidden browser serves, shared by every browser the service creates; records the requests."""

    def __init__(self):
        self.pages: list = []          # aweme/post responses (dict, or an exception to raise)
        self.batches: list = []        # list_begin / list_next batches (dict, or an exception)
        self.mems: list = []           # v0.13: the page's memory reading after each signed request
        self.requests: list[dict] = []
        self.calls: list[str] = []
        self.browsers: list[ScriptedBrowser] = []

    def factory(self, proxy, cookiejar, log):
        br = ScriptedBrowser(self, cookiejar)
        self.browsers.append(br)
        return br


class ScriptedBrowser:
    """``DyBrowser`` stand-in inside the service: keeps the cookies it was created with."""

    def __init__(self, script: Script, cookiejar):
        self.script = script
        self.cookies = {c.name: (c.value, c.domain) for c in (cookiejar or [])}
        self.has_login_cookie = any(n in dy_sign.LOGIN_COOKIES for n in self.cookies)
        self.ready_url, self.env, self.api_timeout = "", {}, 30.0
        self.closed = False

    def open(self, url, timeout=45):
        self.script.calls.append("open")
        self.ready_url, self.env = url, {"ua": "fake"}
        return self.env

    def get_json(self, path, params, timeout=0, retries=3):
        self.script.requests.append({"_path": path, "_login": self.has_login_cookie, **params})
        if self.script.mems:
            self.last_mem = self.script.mems.pop(0)
        r = self.script.pages.pop(0) if self.script.pages else {}
        if isinstance(r, Exception):
            raise r
        return r

    def list_begin(self, url, kind="user", timeout=45):
        self.script.calls.append(f"begin:{kind}")
        return self._batch()

    def list_next(self):
        self.script.calls.append("next")
        return self._batch()

    def list_end(self):
        self.script.calls.append("end")

    def _batch(self):
        b = self.script.batches.pop(0) if self.script.batches else dict(IDLE)
        if isinstance(b, Exception):
            raise b
        return {"captcha": False, "login_wall": False, "end": False, **b}

    def close(self):
        self.closed = True


@pytest.fixture
def service(og_tmp, monkeypatch):
    """An in-process signing service (real protocol over 127.0.0.1) with the scripted browser."""
    monkeypatch.setenv("APPDATA", str(og_tmp / "appdata"))
    for k in ("OG_DY_IDLE", "OG_DY_RELEASE", "OG_DY_RELEASE_MODE", "OG_DY_RELOAD"):
        monkeypatch.delenv(k, raising=False)
    script = Script()
    svc = ds.DyService(browser_factory=script.factory, idle=60, use_qt=False, tick=0.01)
    svc.start()
    t = threading.Thread(target=svc.serve_forever, daemon=True)
    t.start()
    yield script
    svc.stop()
    t.join(5)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    # an anonymous DyClient registers a ttwid on open(): never over the network here
    monkeypatch.setattr(dy_sign.ab, "register_ttwid", lambda *a, **k: "TTWID-ANON")


# ---------------------------------------------------------------- engine-side doubles
class NoNetClient(dy_sign.DyClient):
    """The real ``DyClient`` (cookie handling, ``has_login_cookie``) without network: profile info from
    ``total``; the listing endpoint is Argus-gated like the real one, so the engine signs it in the hidden
    browser (the in-process service). ``wait`` only records."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.total = None
        self.profile_error: Exception | None = None
        self.waits: list[int] = []
        self.api: list[str] = []

    def get_json(self, path, params, timeout=0, retries=3):
        self.api.append(path)
        if path.endswith("/user/profile/other/"):
            if self.profile_error is not None:
                raise self.profile_error
            return {"user": {"nickname": NICK, "aweme_count": self.total}}
        if path.endswith("/user/profile/self/"):           # v0.11: 「登录账号」 (logged in only)
            return {"status_code": 0, "user": {"nickname": ME, "uid": "1234567890123"}}
        self.argus_blocked = True
        raise ArgusBlocked(f"抖音接口 {path} 需要浏览器内核签名")

    def wait(self, ms):
        self.waits.append(ms)

    def browser(self):
        if self._br is None:
            self._br = ds.DyServiceClient(ds.read_state(), proxy=self.proxy, cookiejar=self.cookiejar, log=self._log)
        return self._br


class FakeDl:
    """``base.MediaDownloader`` stand-in: records the queued paths; a file on disk counts as existing."""

    def __init__(self, spec, em, session=None, retries=3):
        self.spec, self.em = spec, em
        self.files: list[Path] = []

    def add(self, url, path, headers=None, size=None) -> bool:
        self.files.append(Path(path))
        return base.file_exists(Path(path))

    def wait(self):
        pass


class FakeEm:
    def __init__(self):
        self.logs: list[tuple[str, str]] = []
        self.incomplete: list[str] = []
        self.errors: list[tuple[str, str]] = []
        self.cuts: list[str] = []            # v0.13: Emitter.rate_cut (the scheduler cools 抖音 down)

    def rate_cut(self, reason=""):
        self.cuts.append(str(reason))

    def log(self, msg, level="info"):
        self.logs.append((level, str(msg)))

    def warn(self, msg):
        self.log(msg, "warn")

    def add_total(self, n=1):
        pass

    def file(self, *a, **k):
        pass

    def mark_incomplete(self, reason=""):
        self.incomplete.append(reason)

    def error(self, msg, need_login=False, kind=None, need_verify=False):
        self.errors.append((kind, str(msg)))

    def text(self, level=None) -> str:
        return "\n".join(m for lv, m in self.logs if level is None or lv == level)


class Run:
    def __init__(self, og_tmp: Path):
        self.folder = og_tmp / "out" / "douyin" / NICK
        self.em = FakeEm()
        self.cl: NoNetClient | None = None
        self.dl: FakeDl | None = None
        self.error: BaseException | None = None

    @property
    def names(self) -> list[str]:
        return [p.name for p in self.dl.files]

    @property
    def marker(self) -> str:
        p = self.folder / INCOMPLETE_FILE
        return p.read_text("utf-8") if p.exists() else ""


def run_profile(og_tmp, monkeypatch, script: Script, *, pages, total=None, batches=(), login=True, rows=None,
                profile_error=None, expect=None, url=None, **opts) -> Run:
    """``DouyinEngine.run`` on a user page; ``login`` writes the login helper's cookies file first."""
    script.pages[:] = list(pages)
    script.batches[:] = list(batches)
    run = Run(og_tmp)

    def make_client(**kw):
        cl = NoNetClient(**kw)
        cl.total, cl.profile_error = total, profile_error
        run.cl = cl
        return cl

    def make_dl(spec, em, session=None, retries=3):
        run.dl = FakeDl(spec, em, session)
        return run.dl

    monkeypatch.setattr(de, "DyClient", make_client)
    monkeypatch.setattr(de, "MediaDownloader", make_dl)
    cookies = {"file": str(write_cookie_file(og_tmp / "douyin.txt", rows))} if login else None
    spec = TaskSpec(url=url or f"https://www.douyin.com/user/{SEC}", platform="douyin", kind="profile",
                    out_dir=str(og_tmp / "out"), cookies=cookies, options=TaskOptions(**opts))
    eng = de.DouyinEngine()
    if expect is None:
        eng.run(spec, run.em)
    else:
        with pytest.raises(expect) as ei:
            eng.run(spec, run.em)
        run.error = ei.value
    return run


def touch(folder: Path, rng) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for i in rng:
        (folder / name(i)).write_bytes(b"x")


def assert_logged_in_wording(run: Run) -> None:
    text = run.em.text()
    assert "未登录" not in text and "提供抖音 cookies" not in text and "请提供 cookies" not in text


# ====================================================================== 1. every work, page by page
def test_logged_in_profile_lists_every_work_over_four_pages(og_tmp, monkeypatch, service):
    pages = api_pages(35, 35, 35, 15)
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, total=120)
    assert r.cl.has_login_cookie and r.cl.cookiejar is not None
    # every work queued once, newest first
    assert r.names == names(range(120))
    # the pure-Python signer was tried once, then every page was signed in the hidden browser WITH the login
    assert r.cl.api == ["/aweme/v1/web/user/profile/self/", "/aweme/v1/web/user/profile/other/",
                        "/aweme/v1/web/aweme/post/"] and r.cl.argus_blocked
    assert f"登录账号：{ME}" in r.em.text()                                  # v0.11: which account is used
    reqs = service.requests
    assert [q["count"] for q in reqs] == ["35"] * 4
    assert [q["max_cursor"] for q in reqs] == ["0"] + [str(p["max_cursor"]) for p in pages[:3]]
    assert [q["need_time_list"] for q in reqs] == ["1", "0", "0", "0"]
    assert all(q["sec_user_id"] == SEC and q["_login"] for q in reqs)
    # a pause between pages (at least 1 s, up to half of it more at random while logged in), none after the last
    assert len(r.cl.waits) == 3 and all(1000 <= w <= 1500 for w in r.cl.waits)
    # logged in: nothing about the anonymous limit, no scroll fallback, the listing is complete
    assert not r.em.text("warn")
    assert_logged_in_wording(r)
    assert not any(c.startswith("begin:") for c in service.calls)
    assert "已获取 120 个作品 / 120" in r.em.text()
    assert not r.em.incomplete and not r.marker
    # the hidden browser received the user's login cookies, session cookies (expiry 0) included
    br = service.browsers[-1]
    assert br.has_login_cookie
    assert br.cookies["sessionid"] == ("dummy-sessionid", ".douyin.com")
    assert br.cookies["sessionid_ss"] == ("dummy-sessionid-ss", ".douyin.com")
    assert br.cookies["msToken"] == ("dummy-mstoken", "www.douyin.com")
    assert {"ttwid", "passport_csrf_token", "sid_tt", "s_v_web_id"} <= set(br.cookies)


def test_logged_in_max_items_stops_paging(og_tmp, monkeypatch, service):
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 15), total=120, max_items=50)
    assert r.names == names(range(50))
    assert [q["count"] for q in service.requests] == ["35", "35"]      # page 3 is never asked for
    assert len(r.cl.waits) == 1 and 1000 <= r.cl.waits[0] <= 1500
    assert not r.em.text("warn") and not r.em.incomplete and not r.marker
    # a small quota asks for smaller pages
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 15), total=120, max_items=20)
    assert r.names == names(range(20)) and service.requests[-1]["count"] == "20"


def test_logged_in_date_filter_stops_inside_page_three(og_tmp, monkeypatch, service):
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 15), total=120,
                    date_from=de._date(aw(80)))
    assert r.names == names(range(81))                                   # work 81 is older than the range
    assert len(service.requests) == 3 and "停止继续翻页" in r.em.text()
    assert not any(c.startswith("begin:") for c in service.calls)
    assert not r.em.incomplete and not r.marker
    assert_logged_in_wording(r)


def test_logged_in_incremental_streak_stops(og_tmp, monkeypatch, service):
    folder = Run(og_tmp).folder
    touch(folder, range(40, 120))                                        # downloaded by an earlier run
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 15), total=120, stop_on_existing=5)
    assert r.names == names(range(45))                                   # 40 new + 5 existing in a row
    assert len(service.requests) == 2 and "连续 5 个作品都已下载过" in r.em.text()
    assert not any(c.startswith("begin:") for c in service.calls)
    assert not r.em.incomplete and not r.marker
    assert_logged_in_wording(r)


# ====================================================================== 2. the login stops working
def test_logged_in_refused_page_is_completed_by_scrolling(og_tmp, monkeypatch, service):
    """Page 3 comes back empty; the scrolled page (same login) delivers the rest: complete, no warning."""
    pages = api_pages(35, 35, last_has_more=1) + [{}]
    batches = [batch(range(18)), batch(range(70, 100)), batch(range(100, 120), has_more=False)]
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, total=120, batches=batches)
    assert r.names == names(range(120))
    assert "抖音第 3 页作品列表返回为空" in r.em.text()
    assert service.calls[-4:] == ["begin:user", "next", "next", "end"]
    assert not r.em.text("warn") and not r.em.incomplete and not r.marker
    assert_logged_in_wording(r)


def test_logged_in_refused_page_says_relogin_and_marks_incomplete(og_tmp, monkeypatch, service):
    pages = api_pages(35, 35, last_has_more=1) + [{}]
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, total=120, batches=[batch(range(18)), IDLE])
    assert r.names == names(range(70))
    assert "begin:user" in service.calls                                 # the scroll fallback was still tried
    warn = r.em.text("warn")
    assert warn == de.LOGIN_REFUSED_HINT.format(got="70 / 120")
    assert "登录可能已过期，或触发了风控" in warn and "「登录管理」" in warn and "「重新登录」" in warn
    assert r.em.incomplete and de.ANON_CAP_REASON not in r.marker and r.marker
    # v0.11 (contract ④): the half-way login problem is an error event too -> the task counts as 「需要登录」
    assert r.em.errors == [("need_login", warn)]
    assert_logged_in_wording(r)


def test_logged_in_refused_page_with_unknown_work_count_still_scrolls(og_tmp, monkeypatch, service):
    pages = api_pages(35) + [{"status_code": 0, "status_msg": "操作太频繁", "aweme_list": []}]
    pages[0]["has_more"] = 1
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, profile_error=RuntimeError("网络错误"),
                    batches=[batch(range(18)), IDLE])
    assert r.names == names(range(35))
    assert "抖音第 2 页作品列表返回为空（抖音返回：操作太频繁）" in r.em.text()
    assert "begin:user" in service.calls
    assert de.LOGIN_REFUSED_HINT.format(got="35") in r.em.text("warn")
    assert r.em.incomplete and r.marker


def test_logged_in_login_wall_says_the_login_expired(og_tmp, monkeypatch, service):
    """The API ends at 70 of 120 and the scrolled page shows 「登录后查看更多作品」 although logged in."""
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120,
                    batches=[batch(range(18), login_wall=True)])
    assert r.names == names(range(70))
    assert service.calls[-2:] == ["begin:user", "end"]                    # no pointless scrolling
    warn = r.em.text("warn")
    assert warn == de.LOGIN_EXPIRED_HINT.format(got="70 / 120")
    assert warn.startswith("抖音登录已失效") and "「重新登录」" in warn
    assert de.LOGIN_HINT not in warn and "cookies" not in warn
    assert r.em.incomplete and "登录已失效" in r.marker
    assert r.em.errors == [("need_login", warn)]
    assert_logged_in_wording(r)


def test_logged_in_refused_page_then_login_wall_warns_once(og_tmp, monkeypatch, service):
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, last_has_more=1) + [{}], total=120,
                    batches=[batch(range(18), login_wall=True)])
    assert r.em.text("warn") == de.LOGIN_EXPIRED_HINT.format(got="70 / 120")


def test_logged_in_first_page_refused_is_rate_limited_with_relogin_advice(og_tmp, monkeypatch, service):
    r = run_profile(og_tmp, monkeypatch, service, pages=[{}], total=120, expect=RateLimitedError)
    msg = str(r.error)
    assert "请稍后再试" in msg and "可能是登录已过期" in msg and "「重新登录」" in msg and "cookies" not in msg


def test_slider_during_the_api_pages_needs_a_human(og_tmp, monkeypatch, service):
    """v0.11: logged in, a slider is NeedVerify (no automatic retry; the scheduler holds 抖音's logged-in tasks)."""
    pages = api_pages(35, 35, 35, 15)
    pages[1] = CaptchaRequired(CAPTCHA_MSG)
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, total=120, expect=NeedVerifyError)
    assert str(r.error) == de.CAPTCHA_VERIFY_MSG and not isinstance(r.error, NeedLogin)
    assert "滑块" in de.CAPTCHA_VERIFY_MSG and "「处理验证」" in de.CAPTCHA_VERIFY_MSG
    assert r.names == names(range(35))                                    # what was queued stays
    assert r.em.incomplete and r.marker                                   # the next run scans everything


def test_slider_while_scrolling_logged_in(og_tmp, monkeypatch, service):
    batches = [batch(range(70, 88)), CaptchaRequired(CAPTCHA_MSG)]
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120, batches=batches,
                    expect=NeedVerifyError)
    assert str(r.error) == de.CAPTCHA_VERIFY_MSG
    assert r.names == names(range(88))
    assert service.calls[-3:] == ["begin:user", "next", "end"]
    assert r.em.incomplete and r.marker


def test_logged_in_collection_refused_page_says_relogin(og_tmp, monkeypatch, service):
    eps = [dict(aw(i), mix_info={"mix_name": "合集B", "statis": {"updated_to_episode": 60}}) for i in range(40)]
    pages = [{"aweme_list": eps[:20], "has_more": 1, "cursor": 20},
             {"aweme_list": eps[20:], "has_more": 1, "cursor": 40},
             {"status_code": 0, "aweme_list": []}]
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, url="https://www.douyin.com/collection/9",
                    batches=[{"items": eps[:10], "has_more": True}, IDLE])
    assert len(r.dl.files) == 40 and all(q["_login"] for q in service.requests)
    assert service.calls[-3:] == ["begin:mix", "next", "end"]
    assert r.em.text("warn") == de.LOGIN_REFUSED_HINT.format(got="40 / 60")
    assert r.em.incomplete and (r.folder / "合集B" / INCOMPLETE_FILE).exists()
    assert_logged_in_wording(r)


def test_listing_errors_by_login_state():
    slider = de._listing_error(CaptchaRequired(CAPTCHA_MSG), logged_in=True)
    assert isinstance(slider, NeedVerifyError) and str(slider) == de.CAPTCHA_VERIFY_MSG
    assert not isinstance(slider, NeedLogin) and slider.kind.value == "need_verify"
    # anonymous: a slider is passing risk control -> rate limited, the scheduler retries later by itself
    slider = de._listing_error(CaptchaRequired(CAPTCHA_MSG))
    assert isinstance(slider, RateLimitedError) and str(slider) == de.ANON_SLIDER_MSG and "自动重试" in str(slider)
    anon = de._listing_error(RuntimeError("抖音接口请求失败: 空响应（风控）"))
    assert isinstance(anon, RateLimitedError) and "「登录管理」里登录抖音" in str(anon) and "cookies" not in str(anon)
    logged = de._listing_error(RuntimeError("抖音接口请求失败: 空响应（风控）"), logged_in=True)
    assert isinstance(logged, RateLimitedError) and "可能是登录已过期" in str(logged) and "「重新登录」" in str(logged)
    assert type(de._listing_error(RuntimeError("HTTP 500"))).__name__ == "TransientError"


def test_expired_login_in_the_cookies_file_is_reported(og_tmp, monkeypatch, service):
    rows = [(d, p, s, PAST if n in ("sessionid", "sessionid_ss") else e, n, v) for d, p, s, e, n, v in LOGIN_ROWS]
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 15), total=50, rows=rows)
    day = time.strftime("%Y-%m-%d", time.localtime(PAST))
    assert r.cl.login_expired and r.em.text("warn") == de.LOGIN_FILE_EXPIRED.format(day=day)
    # only a hint: the cookies are still used and the listing runs as logged in
    assert r.names == names(range(50)) and service.requests[0]["count"] == "35"


# ====================================================================== 3. anonymous wording + the marker
ANON_44 = ("未登录时抖音只提供最新的 44 个作品；"
           "要下载全部，请先在「登录管理」里登录抖音（建议用小号）后重新下载。")


def anon_pages() -> list:
    return api_pages(44, last_has_more=1) + [{}]                            # page 2 refused (anonymous limit)


def test_anonymous_limit_message(og_tmp, monkeypatch, service):
    r = run_profile(og_tmp, monkeypatch, service, pages=anon_pages(), total=417, login=False,
                    batches=[batch(range(18), login_wall=True)])
    assert not r.cl.has_login_cookie and r.names == names(range(44))
    warn = r.em.text("warn")
    assert warn == de.LOGIN_WALL_HINT.format(n=44) and warn.startswith(ANON_44)
    assert "cookies.txt" in warn and "提供抖音 cookies" not in warn
    # Douyin's limit is no failure: the task is not flagged, only the folder remembers it
    assert not r.em.incomplete and de.ANON_CAP_REASON in r.marker
    assert [q["count"] for q in service.requests] == ["50", "50"] and not any(q["_login"] for q in service.requests)


def test_anonymous_limit_with_unknown_work_count(og_tmp, monkeypatch, service):
    r = run_profile(og_tmp, monkeypatch, service, pages=anon_pages(), login=False,
                    profile_error=RuntimeError("网络错误"))
    assert r.names == names(range(44)) and r.em.text("warn").endswith(de.LOGIN_WALL_HINT.format(n=44))
    assert not any(c.startswith("begin:") for c in service.calls)            # nothing to gain anonymously
    assert de.ANON_CAP_REASON in r.marker and not r.em.incomplete


def test_anonymous_listing_that_got_everything_says_nothing(og_tmp, monkeypatch, service):
    r = run_profile(og_tmp, monkeypatch, service, pages=anon_pages(), total=44, login=False)
    assert r.names == names(range(44)) and not r.em.text("warn") and not r.marker


def test_anonymous_limit_then_login_fetches_the_older_works(og_tmp, monkeypatch, service):
    """An anonymous run with 「只补新内容」 gets the newest 44 of 150 and leaves the folder marker; another
    anonymous run keeps its quick incremental stop (and the marker); the first logged-in run ignores the
    incremental stop once, lists all 150 and clears the marker."""
    wall = [batch(range(18), login_wall=True)]
    r1 = run_profile(og_tmp, monkeypatch, service, pages=anon_pages(), total=150, batches=wall, login=False,
                     stop_on_existing=5)
    assert r1.names == names(range(44)) and r1.em.text("warn").startswith(ANON_44)
    assert de.ANON_CAP_REASON in r1.marker and not r1.em.incomplete
    touch(r1.folder, range(44))                                               # "downloaded"

    calls = len(service.calls)
    r2 = run_profile(og_tmp, monkeypatch, service, pages=anon_pages(), total=150, batches=wall, login=False,
                     stop_on_existing=5)
    assert r2.names == names(range(5)) and "连续 5 个作品都已下载过" in r2.em.text()
    assert not r2.em.text("warn") and not any(c.startswith("begin:") for c in service.calls[calls:])
    assert de.ANON_CAP_REASON in r2.marker and not r2.em.incomplete

    r3 = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 35, 10), total=150,
                     stop_on_existing=5)
    assert "本次已登录，忽略「只补新内容」做一次完整扫描" in r3.em.text()
    assert r3.names == names(range(150))                                      # 44 existing + 106 new
    assert not r3.em.text("warn") and not r3.em.incomplete and not r3.marker
    assert service.browsers[-1].has_login_cookie and not service.browsers[0].has_login_cookie


def test_anonymous_marker_is_not_written_by_a_dry_run(og_tmp, monkeypatch, service):
    r = run_profile(og_tmp, monkeypatch, service, pages=anon_pages(), total=150, login=False, dry_run=True,
                    batches=[batch(range(18), login_wall=True)])
    assert r.em.text("warn").startswith(ANON_44) and not r.marker


def test_anonymous_collection_limit_message(og_tmp, monkeypatch, service):
    eps = [dict(aw(i), mix_info={"mix_name": "合集A", "statis": {"updated_to_episode": 60}}) for i in range(20)]
    pages = [{"aweme_list": eps, "has_more": 1, "cursor": 20}, {}]
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, login=False, url="https://www.douyin.com/collection/9",
                    batches=[{"items": eps[:10], "has_more": True, "login_wall": True}])
    assert len(r.dl.files) == 20 and service.requests[0]["_path"] == "/aweme/v1/web/mix/aweme/"
    assert r.em.text("warn").startswith("未登录时抖音只提供该合集的前 20 个作品；要下载全部")


# ====================================================================== 4. scroll budget while logged in
def test_logged_in_scroll_gets_the_longer_budget(og_tmp, monkeypatch, service):
    monkeypatch.setattr(de, "SCROLL_TIMEOUT", 0.0)                          # the anonymous budget: none at all
    monkeypatch.setattr(de, "SCROLL_TIMEOUT_LOGIN", 3600.0)
    batches = [batch(range(18)), batch(range(70, 95)), batch(range(95, 120), has_more=False)]
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120, batches=batches)
    assert r.names == names(range(120)) and "页面滚动超过" not in r.em.text()
    assert "页面已没有更多作品，共获取 120 个" in r.em.text()
    assert not r.em.text("warn") and not r.em.incomplete and not r.marker


def test_logged_in_scroll_budget_runs_out(og_tmp, monkeypatch, service):
    monkeypatch.setattr(de, "SCROLL_TIMEOUT", 3600.0)
    monkeypatch.setattr(de, "SCROLL_TIMEOUT_LOGIN", 0.0)
    batches = [batch(range(70, 90)), batch(range(90, 120), has_more=False)]
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120, batches=batches)
    assert r.names == names(range(90))
    assert "页面滚动超过 0 秒，停止继续加载（已获取 90 个作品）" in r.em.text("warn")
    assert r.em.incomplete and r.marker                                       # the next run fills the gap


def test_scroll_budget_settings(monkeypatch):
    if "OG_DY_SCROLL_TIMEOUT_LOGIN" not in os.environ:
        assert dy_sign.SCROLL_TIMEOUT_LOGIN == 1200.0
    if "OG_DY_SCROLL_TIMEOUT" not in os.environ:
        assert dy_sign.SCROLL_TIMEOUT == 180.0
    assert de.SCROLL_TIMEOUT_LOGIN == dy_sign.SCROLL_TIMEOUT_LOGIN
    monkeypatch.setenv("OG_DY_SCROLL_TIMEOUT_LOGIN", "1800")
    assert dy_sign._env_num("OG_DY_SCROLL_TIMEOUT_LOGIN", 1200.0) == 1800.0
    monkeypatch.setenv("OG_DY_SCROLL_TIMEOUT_LOGIN", "lots")
    assert dy_sign._env_num("OG_DY_SCROLL_TIMEOUT_LOGIN", 1200.0) == 1200.0


class Clock:
    """``time`` as dy_service sees it: a clock the test moves."""

    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def time(self):
        return 1_700_000_000.0 + self.t

    def sleep(self, s):
        self.t += s


def test_service_timers_keep_a_long_logged_in_scroll_session(og_tmp, monkeypatch):
    """20 minutes of list_next calls (each one ~8 s of scrolling, a short pause in between) with the real
    default release / idle timers: the session and the browser stay; a stalled owner loses the session
    after 120 s, the service exits after DEFAULT_IDLE."""
    monkeypatch.setenv("APPDATA", str(og_tmp / "appdata"))
    for k in ("OG_DY_IDLE", "OG_DY_RELEASE", "OG_DY_RELEASE_MODE"):
        monkeypatch.delenv(k, raising=False)
    clk = Clock()
    monkeypatch.setattr(ds, "time", clk)
    script = Script()

    def factory(proxy, cookiejar, log):
        br = script.factory(proxy, cookiejar, log)
        nxt = br.list_next

        def slow_next():
            clk.t += 8.0                      # the page scrolls a few times before its next listing page
            return nxt()
        br.list_next = slow_next
        return br

    svc = ds.DyService(browser_factory=factory, use_qt=False)
    assert (svc.idle, svc.release_after) == (ds.DEFAULT_IDLE, ds.DEFAULT_RELEASE)
    svc._alive = True                         # what start() does, without the socket

    def call(op, **args):
        r = ds._Req(op, args)
        svc._q.put(r)
        svc._tick()
        assert r.done.is_set()
        return r.reply

    login = [{"name": "sessionid", "value": "dummy", "domain": ".douyin.com", "path": "/", "secure": True}]
    script.batches[:] = [batch(range(i, i + 1)) for i in range(200)]
    assert call("list_begin", cid="c1", url=f"https://www.douyin.com/user/{SEC}", cookies=login)["ok"]
    t_start = clk.t
    while clk.t - t_start < 1200:
        clk.t += 2.0                          # the engine queues the batch's works
        svc._tick()
        assert call("list_next", cid="c1")["ok"]
    assert not svc.released and svc._alive and svc._list_cid == "c1"
    assert len(script.browsers) == 1 and script.browsers[0].has_login_cookie and not script.browsers[0].closed
    # the owner stalls: the session is kept for 120 s, then the page is released ...
    clk.t += 100
    svc._tick()
    assert not svc.released and svc._list_cid == "c1"
    clk.t += 25
    svc._tick()
    assert svc.released and svc._list_cid == "" and script.browsers[0].closed and svc._alive
    # ... and the service exits once nothing came for DEFAULT_IDLE seconds
    clk.t += ds.DEFAULT_IDLE - 125 + 1
    svc._tick()
    assert not svc._alive and svc.exit_reason == "idle"


# ====================================================================== 5. v0.11: one page scroll at a time, samples
def _client(**kw) -> ds.DyServiceClient:
    return ds.DyServiceClient(ds.read_state(), **kw)


LOGIN_JAR = [type("Ck", (), dict(name="sessionid", value="dummy", domain=".douyin.com", path="/", secure=True))()]


def test_two_logged_in_tasks_queue_for_the_page_scroll(service, monkeypatch):
    """A second task's list_begin waits for the running scroll session instead of ending it (v0.10 ended it:
    「不完整」 and a full re-scan for the first task); it gets the browser once the first one is done."""
    monkeypatch.setattr(ds, "LIST_WAIT_POLL", 0.05)
    service.batches[:] = [batch(range(0, 3)), batch(range(3, 6)), batch(range(10, 13)), batch(range(13, 16))]
    logs: list[str] = []
    a, b = _client(cookiejar=LOGIN_JAR), _client(cookiejar=LOGIN_JAR, log=logs.append)
    assert [x["aweme_id"] for x in a.list_begin(f"https://www.douyin.com/user/{SEC}")["items"]] == ["7000000",
                                                                                                    "7000001",
                                                                                                    "7000002"]
    got: dict = {}
    t = threading.Thread(target=lambda: got.setdefault("b", b.list_begin("https://www.douyin.com/user/other")))
    t.start()
    time.sleep(0.6)
    assert t.is_alive() and "b" not in got, "the second list_begin must wait"
    assert any("排队等待" in m for m in logs), logs
    # the first task's session is untouched meanwhile
    assert a.list_next()["items"][0]["aweme_id"] == "7000003"
    assert service.calls.count("begin:user") == 1 and "end" not in service.calls
    a.list_end()
    t.join(10)
    assert not t.is_alive() and got["b"]["items"][0]["aweme_id"] == str(7_000_010)
    assert service.calls == ["begin:user", "next", "end", "begin:user"]
    with pytest.raises(RuntimeError, match="另一个任务"):
        a.list_next()                     # the session belongs to the second task now
    b.list_end()


def test_switching_cookies_waits_for_a_running_scroll(service, monkeypatch):
    """An anonymous task's ``open`` (other cookies) must not recreate the browser under a logged-in scroll."""
    monkeypatch.setattr(ds, "LIST_WAIT_POLL", 0.05)
    service.batches[:] = [batch(range(0, 3))]
    a = _client(cookiejar=LOGIN_JAR)
    a.list_begin(f"https://www.douyin.com/user/{SEC}")
    anon = _client()
    done = threading.Event()
    t = threading.Thread(target=lambda: (anon.open("https://www.douyin.com/user/x"), done.set()))
    t.start()
    time.sleep(0.5)
    assert not done.is_set() and len(service.browsers) == 1 and not service.browsers[0].closed
    a.list_end()
    assert done.wait(10)
    assert len(service.browsers) == 2 and service.browsers[0].closed and not service.browsers[1].has_login_cookie


def test_a_task_that_dies_mid_scroll_frees_the_page(service, monkeypatch):
    """The owner's connection closes without list_end (worker killed): the session ends, the next one starts."""
    monkeypatch.setattr(ds, "LIST_WAIT_POLL", 0.05)
    service.batches[:] = [batch(range(0, 3)), batch(range(10, 13))]
    a, b = _client(cookiejar=LOGIN_JAR), _client(cookiejar=LOGIN_JAR)
    a.list_begin(f"https://www.douyin.com/user/{SEC}")
    a.close()                                             # the socket goes away, no list_end
    batch_b = b.list_begin("https://www.douyin.com/user/other")
    assert batch_b["items"][0]["aweme_id"] == str(7_000_010)
    assert service.calls == ["begin:user", "end", "begin:user"]
    b.list_end()


def test_list_wait_has_an_end(service, monkeypatch):
    monkeypatch.setattr(ds, "LIST_WAIT_POLL", 0.02)
    monkeypatch.setattr(ds, "LIST_WAIT_MAX", 0.3)
    service.batches[:] = [batch(range(0, 3))]
    a, b = _client(cookiejar=LOGIN_JAR), _client(cookiejar=LOGIN_JAR)
    a.list_begin(f"https://www.douyin.com/user/{SEC}")
    with pytest.raises(RuntimeError, match="等待另一个任务的抖音页面滚动超过"):
        b.list_begin("https://www.douyin.com/user/other")
    assert service.calls == ["begin:user"]                # nothing taken over
    a.list_end()


def test_logged_in_pages_leave_structure_samples_only(og_tmp, monkeypatch, service):
    capture.reset()
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 15), total=50)
    assert r.names == names(range(50))
    root = og_tmp / "appdata" / "COZONE" / "captures" / "douyin"
    files = sorted(root.glob("*_aweme_post.json"))
    assert files, "a logged-in listing keeps the shape of its pages"
    raw = "".join(f.read_text("utf-8") for f in files)
    for secret in ("7000000", NICK, ME, "cdn.example", "work 0", SEC, "dummy"):
        assert secret not in raw, secret
    import json as _json

    shape = _json.loads(files[0].read_text("utf-8"))["shape"]["{}"]
    assert shape["has_more"] == {"=": 1} and shape["aweme_list"]["[]"] in (35, 15)
    item = shape["aweme_list"]["item"]["{}"]
    assert item["aweme_id"] == "str" and set(item["author"]["{}"]) == {"nickname", "sec_uid"}
    # an anonymous run writes nothing
    capture.reset()
    for f in root.glob("*.json"):
        f.unlink()
    run_profile(og_tmp, monkeypatch, service, pages=anon_pages(), total=44, login=False)
    assert not list(root.glob("*.json"))


# ====================================================================== 6. v0.11 final: limited runs keep the marker
V010_CAP = "2026-10-20 12:00 " + de.ANON_CAP_REASON + "\n"          # the one-line marker a v0.10 anonymous run left


@pytest.mark.parametrize("seed", ["v010", "v011"])
@pytest.mark.parametrize("limit", ["max_items", "date_from"])
def test_limited_logged_in_run_keeps_the_anonymous_cap_marker(og_tmp, monkeypatch, service, seed, limit):
    """Checklist §5 steps 3 and 4 on a profile downloaded anonymously before (newest 44 of 150 on disk): the
    logged-in 「最多 3 条」 (or date range) run must not consume the anonymous-cap marker, so the next logged-in
    「只补新内容」 run still scans everything once and fetches the 106 older works."""
    folder = Run(og_tmp).folder
    if seed == "v010":
        touch(folder, range(44))
        (folder / INCOMPLETE_FILE).write_text(V010_CAP, "utf-8")
    else:
        r0 = run_profile(og_tmp, monkeypatch, service, pages=anon_pages(), total=150, login=False,
                         stop_on_existing=10, batches=[batch(range(18), login_wall=True)])
        assert de.ANON_CAP_REASON in r0.marker
        touch(folder, range(44))
    opts = {"max_items": 3} if limit == "max_items" else {"date_from": de._date(aw(5))}
    r3 = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 35, 10), total=150,
                     stop_on_existing=10, **opts)
    assert len(r3.names) == (3 if limit == "max_items" else 6)
    st = IncompleteMarker(r3.folder).read()
    assert st["kind"] == CAP and st["reason"] == de.ANON_CAP_REASON, "a limited run keeps the marker"
    assert st["limited"] == [run_range(TaskOptions(**opts))], "... and records the range it scanned completely"
    want = "「最多 3 条」" if limit == "max_items" else "「日期范围」"
    assert f"本次已登录，但设了{want}，只完整检查这个范围" in r3.em.text()
    assert "做一次完整扫描" not in r3.em.text() and not r3.em.incomplete
    # the same limited run again (a subscription with its own 最多 N 条): that range is done, the update is incremental
    n0 = len(service.requests)
    r3b = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 35, 10), total=150,
                      stop_on_existing=10, **opts)
    assert "只完整检查这个范围" not in r3b.em.text() and len(service.requests) - n0 == 1
    assert IncompleteMarker(r3b.folder).read()["limited"] == st["limited"]
    r4 = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 35, 10), total=150, stop_on_existing=10)
    assert "本次已登录，忽略「只补新内容」做一次完整扫描" in r4.em.text()
    assert r4.names == names(range(150)) and not r4.marker                 # 44 existing + 106 older works


def test_limited_run_keeps_an_interrupted_marker_and_names_the_limit(og_tmp, monkeypatch, service):
    """Any marker that forces a full scan (here: interrupted) survives a limited run, whose warning says the limit
    instead of promising a full scan; the next run without limits scans everything and clears it."""
    folder = Run(og_tmp).folder
    touch(folder, range(40))
    folder.joinpath(INCOMPLETE_FILE).write_text("2026-10-28 08:00 rate_limited: 抖音接口被风控\n", "utf-8")
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 15), total=120, stop_on_existing=5,
                    max_items=10)
    assert r.names == names(range(10)) and "rate_limited" in r.marker
    assert ("上次扫描未完整（被限流或接口中断）：本次设了「最多 10 条」，只完整检查这个范围，"
            "其余的留到下次不加限制的运行补齐") in r.em.text("warn")
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 15), total=120, stop_on_existing=5)
    assert "上次扫描未完整（被限流或接口中断），本次忽略「只补新内容」做一次完整扫描" in r.em.text("warn")
    assert r.names == names(range(120)) and not r.marker


def test_collection_is_always_paged_to_its_end(og_tmp, monkeypatch, service):
    """A 合集 is listed by episode (new episodes last): 「只补新内容」 must not stop at the first episodes on disk, or
    an appended episode would never be downloaded; the interrupted marker of the mix folder is cleared by that
    complete listing, and a run limited by 「最多 N 条」 keeps it."""
    eps = [dict(aw(i), mix_info={"mix_name": "合集C", "statis": {"updated_to_episode": 41}}) for i in range(41)]
    eps.reverse()                                                            # episode order: oldest first

    def pages():
        return [{"aweme_list": eps[:20], "has_more": 1, "cursor": 20},
                {"aweme_list": eps[20:40], "has_more": 1, "cursor": 40},
                {"aweme_list": eps[40:], "has_more": 0, "cursor": 41}]

    mix = Run(og_tmp).folder / "合集C"
    touch(mix, range(1, 41))                                                 # every episode but the newest one
    mix.joinpath(INCOMPLETE_FILE).write_text("2026-10-28 08:00 transient: 合集列表中断\n", "utf-8")
    url = "https://www.douyin.com/collection/9"
    r = run_profile(og_tmp, monkeypatch, service, pages=pages(), url=url, stop_on_existing=10, max_items=5)
    assert len(r.dl.files) == 5 and (mix / INCOMPLETE_FILE).exists(), "a limited run keeps the marker"
    asked = len(service.requests)
    r = run_profile(og_tmp, monkeypatch, service, pages=pages(), url=url, stop_on_existing=10)
    assert [p.name for p in r.dl.files] == [name(i) for i in range(40, -1, -1)]   # all 41, the new one last
    assert "合集按集数排列（新的一集在最后）：每次都检查全部集数" in r.em.text()
    assert "增量更新" not in r.em.text() and len(service.requests) - asked == 3
    assert not (mix / INCOMPLETE_FILE).exists() and not r.em.incomplete

# ---------------------------------------------------------------- v0.12: a dead page, the scroll budget's rounds
def test_a_crashed_page_is_an_interruption_not_a_login_problem(og_tmp, monkeypatch, service):
    """The hidden page's render process dies while scrolling (dy_sign.BrowserCrashed through the service): the works
    so far are kept, the listing is marked incomplete (the next run fills the gap) - no 「登录可能已过期，或触发了
    风控」 and no need_login error event (v0.11 counted it as 「需要登录」)."""
    batches = [batch(range(70, 90)), dy_sign.BrowserCrashed()]
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120, batches=batches)
    assert r.names == names(range(90))
    warn = r.em.text("warn")
    assert warn == f"{dy_sign.BROWSER_CRASHED}（已获取 90 个作品）"
    assert "登录" not in warn and "风控" not in warn and r.em.errors == []
    assert r.em.incomplete and dy_sign.BROWSER_CRASHED in r.marker
    assert IncompleteMarker(r.folder).forces_full_scan(logged_in=True), "the next run scans everything"
    assert "depth" not in IncompleteMarker(r.folder).read() or IncompleteMarker(r.folder).read()["depth"] is None


def test_the_scroll_budget_cut_at_the_same_depth_rests_after_two_rounds(og_tmp, monkeypatch, service):
    """The logged-in scroll budget ends the listing at the same work twice, 6 hours apart: the next updates are
    incremental (one API page) until the re-check 7 days later (v0.11: every update scrolled for 20 minutes)."""
    from cozone.engines import common

    clock = [float(T0)]
    monkeypatch.setattr(common, "clock", lambda: clock[0])
    monkeypatch.setattr(de, "SCROLL_TIMEOUT_LOGIN", 0.0)
    # the first download is cut (no round: it was no full scan), then two forced full scans 7 hours apart
    for hours, forced in ((0, False), (7, True), (7, True)):
        clock[0] += hours * 3600
        r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120,
                        batches=[batch(range(70, 90)), batch(range(90, 120), has_more=False)], stop_on_existing=5)
        assert r.names == names(range(90)) and "页面滚动超过 0 秒" in r.em.text("warn")
        assert ("做一次完整扫描" in r.em.text("warn")) == forced
        touch(r.folder, range(90))                                # (FakeDl writes nothing)
    st = IncompleteMarker(r.folder).read()
    assert st["depth"] == 90 and st["stuck"] == 2 and common._resting(st)
    assert "下次完整扫描" in r.em.text("warn")
    clock[0] += 8 * 3600
    seen = len(service.calls)
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120, stop_on_existing=5)
    assert "每 7 天完整扫描一次" in r.em.text() and r.names == names(range(5))
    assert "begin:user" not in service.calls[seen:], "the incremental update stopped on the first page"
    assert common._resting(IncompleteMarker(r.folder).read())


def test_api_risk_control_at_the_same_page_rests_after_two_rounds(og_tmp, monkeypatch, service):
    """(reviewer) Douyin's risk control refuses the second API page of every forced full scan: the depth is recorded,
    two rounds 7 hours apart make the folder rest, and the next update reads one page only."""
    from cozone.engines import common

    clock = [float(T0)]
    monkeypatch.setattr(common, "clock", lambda: clock[0])
    refused = RuntimeError("抖音接口被风控（测试）")
    for hours, forced in ((0, False), (7, True), (7, True)):
        clock[0] += hours * 3600
        r = run_profile(og_tmp, monkeypatch, service, pages=[api_pages(35, 35)[0], refused], total=120,
                        stop_on_existing=5)
        assert r.names == names(range(35)) and "作品列表获取中断" in r.em.text("warn") and r.em.incomplete
        assert ("做一次完整扫描" in r.em.text("warn")) == forced
        touch(r.folder, range(35))                                # (FakeDl writes nothing)
    st = IncompleteMarker(r.folder).read()
    assert (st["depth"], st["stuck"]) == (35, 2) and common._resting(st) and "下次完整扫描" in r.em.text("warn")
    clock[0] += 8 * 3600
    asked = len(service.requests)
    r = run_profile(og_tmp, monkeypatch, service, pages=[api_pages(35, 35)[0], refused], total=120,
                    stop_on_existing=5)
    assert "每 7 天完整扫描一次" in r.em.text() and not r.em.incomplete and len(service.requests) - asked == 1
    assert common._resting(IncompleteMarker(r.folder).read())


def test_a_page_that_stops_loading_at_the_same_work_rests_after_two_rounds(og_tmp, monkeypatch, service):
    """(reviewer) Logged in, the scrolled page stops giving works at the same place (idle) in every forced full scan:
    the depth is recorded and two rounds 7 hours apart make the folder rest."""
    from cozone.engines import common

    clock = [float(T0)]
    monkeypatch.setattr(common, "clock", lambda: clock[0])
    for hours, forced in ((0, False), (7, True), (7, True)):
        clock[0] += hours * 3600
        r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120,
                        batches=[batch(range(70, 90)), dict(IDLE)], stop_on_existing=5)
        assert r.names == names(range(90)) and r.em.incomplete
        assert ("做一次完整扫描" in r.em.text("warn")) == forced
        touch(r.folder, range(90))                                # (FakeDl writes nothing)
    st = IncompleteMarker(r.folder).read()
    assert (st["depth"], st["stuck"]) == (90, 2) and common._resting(st)


def test_a_profile_without_a_readable_name_still_plans_from_the_folder_marker(og_tmp, monkeypatch, service):
    """(reviewer) The profile API gives no nickname, so the author folder is known from the first page only.  Its
    marker still plans the run: a forced full scan for a gap (before: an incremental run of 5 works that then
    cleared the marker without looking at the gap), and a 「只补新内容」 run keeps a gaveup marker."""
    folder = og_tmp / "out" / "douyin" / NICK
    touch(folder, range(70))
    IncompleteMarker(folder).set("上次扫描被风控中断（测试）")
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), stop_on_existing=5,
                    profile_error=RuntimeError("获取失败（测试）"))
    assert len(r.names) == 70 and "做一次完整扫描" in r.em.text("warn")
    assert not IncompleteMarker(folder).exists(), "the complete full scan closed the gap"
    IncompleteMarker(folder).set("1 个文件下载失败", "gaveup", 2, ["20200101_1_1.mp4"])
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), stop_on_existing=5,
                    profile_error=RuntimeError("获取失败（测试）"))
    assert len(r.names) == 5 and IncompleteMarker(folder).read()["kind"] == "gaveup"


def test_a_network_that_goes_down_half_way_is_no_gap_of_the_listing(og_tmp, monkeypatch, service):
    """(reviewer) The network goes down after the first API page: the task ends as this machine's problem
    (NetworkDownError, original text kept) - no 「获取中断」 and no listing marker (the worker marks the folder)."""
    from cozone.core.errors import NetworkDownError

    dns = ("抖音接口请求失败: 网络错误 ConnectionError: HTTPSConnectionPool(host='www.douyin.com', port=443): Max "
           "retries exceeded (Caused by NameResolutionError(\"Failed to resolve 'www.douyin.com' ([Errno 11001] "
           "getaddrinfo failed)\"))")
    r = run_profile(og_tmp, monkeypatch, service, pages=[api_pages(35, 35)[0], RuntimeError(dns)], total=120,
                    expect=NetworkDownError)
    assert "getaddrinfo failed" in str(r.error) and r.names == names(range(35))
    assert "获取中断" not in r.em.text() and r.marker == "" and not r.em.incomplete
    crashed = de._listing_error(dy_sign.BrowserCrashed(), logged_in=True)   # the signer died: no login problem
    assert isinstance(crashed, de.TransientError) and str(crashed) == dy_sign.BROWSER_CRASHED


# ---------------------------------------------------------------- v0.13: a cut cools 抖音 down, a crash has a depth
def test_the_risk_control_cut_tells_the_scheduler(og_tmp, monkeypatch, service):
    """Risk control refuses page 2 after 35 works: the listing also sends rate_cut (the scheduler cools 抖音 down for 2
    minutes and doubles its interval, so the next 抖音 task does not take the 小号 straight into it)."""
    refused = RuntimeError("抖音接口被风控（测试）")
    r = run_profile(og_tmp, monkeypatch, service, pages=[api_pages(35, 35)[0], refused], total=120)
    assert r.names == names(range(35)) and r.em.incomplete and "作品列表获取中断" in r.em.text("warn")
    assert r.em.cuts == ["作品列表被风控截断"]


def test_the_logged_in_refusal_tells_the_scheduler(og_tmp, monkeypatch, service):
    """Logged in, page 3 comes back empty and the scrolled page brings nothing more either."""
    pages = api_pages(35, 35, last_has_more=1) + [{}]
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, total=120, batches=[batch(range(18)), IDLE])
    assert r.em.text("warn") == de.LOGIN_REFUSED_HINT.format(got="70 / 120")
    assert r.em.cuts == ["已登录，但抖音没有返回更多作品"] and r.em.errors[0][0] == "need_login"


def test_a_collection_refused_or_cut_tells_the_scheduler(og_tmp, monkeypatch, service):
    eps = [dict(aw(i), mix_info={"mix_name": "合集B", "statis": {"updated_to_episode": 60}}) for i in range(40)]
    url = "https://www.douyin.com/collection/9"
    pages = [{"aweme_list": eps[:20], "has_more": 1, "cursor": 20},
             {"aweme_list": eps[20:], "has_more": 1, "cursor": 40}, {"status_code": 0, "aweme_list": []}]
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, url=url, batches=[{"items": eps[:10], "has_more": True},
                                                                                IDLE])
    assert r.em.cuts == ["已登录，但抖音没有返回更多作品"]
    pages = [{"aweme_list": eps[:20], "has_more": 1, "cursor": 20}, RuntimeError("抖音接口被风控（测试）")]
    r = run_profile(og_tmp, monkeypatch, service, pages=pages, url=url)
    assert r.em.incomplete and r.em.cuts == ["合集列表被风控截断"]


def test_listings_that_were_not_cut_tell_the_scheduler_nothing(og_tmp, monkeypatch, service):
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 15), total=120)
    assert r.em.cuts == []
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, last_has_more=1) + [{}], total=120,
                    batches=[batch(range(18)), batch(range(70, 100)), batch(range(100, 120), has_more=False)])
    assert r.em.cuts == [] and not r.em.incomplete, "a refused page the scroll completed"
    r = run_profile(og_tmp, monkeypatch, service, pages=anon_pages(), total=417, login=False,
                    batches=[batch(range(18), login_wall=True)])
    assert r.em.cuts == [], "the anonymous limit"
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120,
                    batches=[batch(range(70, 90)), dy_sign.BrowserCrashed()])
    assert r.em.cuts == [] and r.em.incomplete, "a crash"


def test_a_page_that_crashes_at_the_same_depth_rests_after_two_rounds(og_tmp, monkeypatch, service):
    """The scrolled page's render process dies at the same work in two forced full scans 7 hours apart: the depth is
    recorded like the other cuts and the folder rests - the next updates read one API page instead of scrolling with
    the 小号 to the crash again."""
    from cozone.engines import common

    clock = [float(T0)]
    monkeypatch.setattr(common, "clock", lambda: clock[0])
    for hours, forced in ((0, False), (7, True), (7, True)):
        clock[0] += hours * 3600
        r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120,
                        batches=[batch(range(70, 90)), dy_sign.BrowserCrashed()], stop_on_existing=5)
        assert r.names == names(range(90)) and dy_sign.BROWSER_CRASHED in r.em.text("warn") and r.em.incomplete
        assert ("做一次完整扫描" in r.em.text("warn")) == forced
        touch(r.folder, range(90))                                # (FakeDl writes nothing)
    st = IncompleteMarker(r.folder).read()
    assert (st["depth"], st["stuck"]) == (90, 2) and common._resting(st)
    assert "下次完整扫描" in r.em.text("warn")
    clock[0] += 8 * 3600
    seen = len(service.calls)
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120, stop_on_existing=5)
    assert "每 7 天完整扫描一次" in r.em.text() and r.names == names(range(5))
    assert "begin:user" not in service.calls[seen:], "the incremental update stopped on the first page"


def test_a_signing_page_that_dies_on_the_api_pages_reports_its_depth_too(og_tmp, monkeypatch, service):
    """The signing page's render process dies on the third API page (after 70 works) in two forced full scans 7 hours
    apart: like the risk-control cut, the depth goes into the marker and the folder rests - no rate_cut (a crash is no
    rate limit)."""
    from cozone.engines import common

    clock = [float(T0)]
    monkeypatch.setattr(common, "clock", lambda: clock[0])
    for hours, forced in ((0, False), (7, True), (7, True)):
        clock[0] += hours * 3600
        pages = api_pages(35, 35, last_has_more=1) + [dy_sign.BrowserCrashed()]
        r = run_profile(og_tmp, monkeypatch, service, pages=pages, total=120, stop_on_existing=5)
        warn = r.em.text("warn")
        assert r.names == names(range(70)) and "作品列表获取中断" in warn and dy_sign.BROWSER_CRASHED in warn
        assert r.em.incomplete and r.em.cuts == [] and ("做一次完整扫描" in warn) == forced
        touch(r.folder, range(70))
    st = IncompleteMarker(r.folder).read()
    assert (st["depth"], st["stuck"]) == (70, 2) and common._resting(st)
    assert "下次完整扫描" in r.em.text("warn")


def test_the_hidden_page_memory_goes_into_the_task_log(og_tmp, monkeypatch, service):
    """Per signed API page and per scroll batch a debug line with the renderer's private memory and the works on the
    page; once more at info when the listing ends (the last reading)."""
    from cozone.engines.dy_sign import mem_text

    service.mems[:] = [{"mb": 640.0, "cards": 12}, {"mb": 702.5, "cards": 12}]
    batches = [dict(batch(range(70, 90)), mem={"mb": 811.0, "cards": 90}),
               dict(batch(range(90, 120), has_more=False), mem={"mb": 905.4, "cards": 120})]
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35), total=120, batches=batches)
    assert r.names == names(range(120))
    debug = [m for lv, m in r.em.logs if lv == "debug" and m.startswith("内置浏览器内存")]
    assert debug == [mem_text("抖音", m) for m in ({"mb": 640.0, "cards": 12}, {"mb": 702.5, "cards": 12},
                                                   {"mb": 811.0, "cards": 90}, {"mb": 905.4, "cards": 120})]
    assert debug[0] == "内置浏览器内存（抖音）：渲染进程 640 MB，页面卡片 12 个"
    final = [m for lv, m in r.em.logs if lv == "info" and m.startswith("内置浏览器内存")]
    assert final == ["内置浏览器内存（抖音，列表结束）：渲染进程 905 MB，页面卡片 120 个"]
    # without readings (an older service / no browser) nothing is said
    for br in service.browsers:
        br.__dict__.pop("last_mem", None)
    r = run_profile(og_tmp, monkeypatch, service, pages=api_pages(35, 35, 35, 15), total=120)
    assert not [m for _, m in r.em.logs if m.startswith("内置浏览器内存")]

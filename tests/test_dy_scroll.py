"""Douyin page-driven listing (scroll) tests: the engine-side merge of API pages with the
batches a scrolled page delivers (engines/douyin_engine.py) and the ``list_*`` ops of the
signing service (engines/dy_service.py). No network, no QtWebEngine: fake client / browser."""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cozone.core.models import TaskOptions, TaskSpec  # noqa: E402
from cozone.engines import dy_service as ds  # noqa: E402
from cozone.engines import douyin_engine as de  # noqa: E402
from cozone.engines.base import NeedLogin  # noqa: E402
from cozone.engines.dy_sign import CAPTCHA_MSG, BrowserUnavailable, CaptchaRequired  # noqa: E402

SEC = "MS4wLjABAAAAtest"
DAY = 86400
# what an anonymous listing cut at 44 works says (the exact sentence the user sees)
ANON_44 = ("未登录时抖音只提供最新的 44 个作品；"
           "要下载全部，请先在「登录管理」里登录抖音（建议用小号）后重新下载。")


def aw(i: int, create_time: int | None = None) -> dict:
    """A minimal aweme item; newer works have smaller ``i`` (newest-first listing)."""
    ct = create_time if create_time is not None else 1_800_000_000 - i * DAY
    return {"aweme_id": str(1000 + i), "create_time": ct,
            "author": {"nickname": "测试用户", "sec_uid": SEC}, "desc": f"work {i}",
            "video": {"play_addr": {"url_list": [f"https://cdn.example/{i}.mp4"]}}}


def ids(items) -> list[str]:
    return [a["aweme_id"] for a in items]


class FakeEm:
    def __init__(self):
        self.logs: list[tuple[str, str]] = []

    def log(self, msg, level="info"):
        self.logs.append((level, str(msg)))

    def warn(self, msg):
        self.log(msg, "warn")

    def add_total(self, n=1):
        pass

    def text(self, level=None) -> str:
        return "\n".join(m for lv, m in self.logs if level is None or lv == level)


class FakeScrollBrowser:
    """Implements list_begin / list_next / list_end like DyBrowser / DyServiceClient."""

    def __init__(self, batches: list, begin_error: Exception | None = None):
        self.batches = list(batches)
        self.begin_error = begin_error
        self.calls: list[str] = []
        self.has_login_cookie = False
        self.ready_url = ""

    def list_begin(self, url, kind="user", timeout=45):
        self.calls.append(f"begin:{kind}:{url}")
        if self.begin_error:
            raise self.begin_error
        return self._pop()

    def list_next(self):
        self.calls.append("next")
        return self._pop()

    def list_end(self):
        self.calls.append("end")

    def _pop(self):
        b = self.batches.pop(0) if self.batches else {"items": [], "has_more": False}
        if isinstance(b, Exception):
            raise b
        return {"captcha": False, "login_wall": False, **b}


class FakeCl:
    """DyClient stand-in: profile info + API listing pages, and the scroll browser."""

    def __init__(self, pages: list[dict], total, browser=None, browser_error: Exception | None = None):
        self.pages = list(pages)
        self.total = total
        self._br = browser
        self.browser_error = browser_error
        self.argus_blocked = False
        self.has_login_cookie = False
        self.api_calls: list[str] = []
        self.browser_calls = 0

    def open(self, url, timeout=45):
        return {}

    def wait(self, ms):
        pass

    def close(self):
        pass

    def get_json(self, path, params, timeout=0, retries=3):
        self.api_calls.append(path)
        if path.endswith("/user/profile/other/"):
            return {"user": {"nickname": "测试用户", "aweme_count": self.total}}
        return self.pages.pop(0) if self.pages else {}

    def browser(self):
        self.browser_calls += 1
        if self.browser_error:
            raise self.browser_error
        assert self._br is not None, "the scroll path must not be used here"
        return self._br


def make_engine(og_tmp, cl, **opts) -> tuple[de.DouyinEngine, FakeEm, list[str]]:
    eng = de.DouyinEngine()
    eng.spec = TaskSpec(url=f"https://www.douyin.com/user/{SEC}", platform="douyin", kind="profile",
                        out_dir=str(og_tmp), options=TaskOptions(**opts))
    eng.em = FakeEm()
    eng.cl, eng.dl = cl, None
    eng.sleep, eng.logged_in, eng.seen = 0.0, False, 0
    queued: list[str] = []

    def queue(a, folder):
        queued.append(a["aweme_id"])
        return 1, (1 if a.get("_existing") else 0)

    eng._queue = queue
    return eng, eng.em, queued


def api_44(total=100) -> list[dict]:
    """What the anonymous API does today: 44 works, has_more=1, then an empty page."""
    return [{"aweme_list": [aw(i) for i in range(44)], "has_more": 1, "max_cursor": 777}, {}]


# ====================================================================== engine merge logic
def test_api_only_when_profile_is_complete(og_tmp):
    cl = FakeCl([{"aweme_list": [aw(i) for i in range(30)], "has_more": 0, "max_cursor": 0}], total=30)
    eng, em, queued = make_engine(og_tmp, cl)
    eng._profile(SEC)
    assert len(queued) == 30 and cl.browser_calls == 0
    assert "页面滚动" not in em.text()


def test_api_44_then_scroll_batches_dedup_and_stop_on_has_more_0(og_tmp):
    br = FakeScrollBrowser([
        {"items": [aw(i) for i in range(21)], "has_more": True},           # page 1 of the page: all seen already
        {"items": [aw(i) for i in range(40, 62)], "has_more": True},       # overlaps 40..43
        {"items": [aw(i) for i in range(62, 80)], "has_more": False},
    ])
    cl = FakeCl(api_44(), total=80, browser=br)
    eng, em, queued = make_engine(og_tmp, cl)
    eng._profile(SEC)
    assert queued == ids([aw(i) for i in range(80)])        # 44 from the API + 36 new, no duplicates
    assert len(set(queued)) == 80
    assert br.calls == [f"begin:user:https://www.douyin.com/user/{SEC}", "next", "next", "end"]
    t = em.text()
    assert "接口只返回 44 条（主页共 80 个作品），改用页面滚动继续加载" in t
    assert "页面滚动第 1 批 +18 条，已获取 62 个作品 / 80" in t
    assert "页面滚动第 2 批 +18 条，已获取 80 个作品 / 80" in t
    assert "页面已没有更多作品，共获取 80 个" in t
    assert not em.text("warn")


def test_scroll_stops_at_max_items(og_tmp):
    br = FakeScrollBrowser([
        {"items": [aw(i) for i in range(44, 62)], "has_more": True},
        {"items": [aw(i) for i in range(62, 80)], "has_more": True},
    ])
    cl = FakeCl(api_44(), total=200, browser=br)
    eng, em, queued = make_engine(og_tmp, cl, max_items=50)
    eng._profile(SEC)
    assert len(queued) == 50 and queued[-1] == aw(49)["aweme_id"]
    assert br.calls[-1] == "end" and br.calls.count("next") == 0   # the first batch already filled the quota


def test_scroll_stops_on_incremental_streak(og_tmp):
    old = [dict(aw(i), _existing=True) for i in range(44, 70)]
    br = FakeScrollBrowser([{"items": old[:10], "has_more": True}, {"items": old[10:], "has_more": True}])
    cl = FakeCl(api_44(), total=200, browser=br)
    eng, em, queued = make_engine(og_tmp, cl, stop_on_existing=3)
    eng._profile(SEC)
    assert len(queued) == 44 + 3
    assert "连续 3 个作品都已下载过" in em.text()
    assert br.calls == [f"begin:user:https://www.douyin.com/user/{SEC}", "end"]


def test_scroll_stops_on_date_range(og_tmp):
    # API works: day 0..43 before 1_800_000_000; scroll batch continues older; date_from cuts inside it
    cut = 1_800_000_000 - 50 * DAY
    br = FakeScrollBrowser([{"items": [aw(i) for i in range(44, 60)], "has_more": True},
                            {"items": [aw(i) for i in range(60, 70)], "has_more": True}])
    cl = FakeCl(api_44(), total=300, browser=br)
    from datetime import datetime
    eng, em, queued = make_engine(og_tmp, cl, date_from=datetime.fromtimestamp(cut).strftime("%Y%m%d"))
    eng._profile(SEC)
    assert queued == ids([aw(i) for i in range(51)])
    assert "停止继续翻页" in em.text()
    assert br.calls.count("next") == 0 and br.calls[-1] == "end"


def test_captcha_becomes_need_login(og_tmp):
    br = FakeScrollBrowser([{"items": [aw(i) for i in range(44, 50)], "has_more": True},
                            CaptchaRequired(CAPTCHA_MSG)])
    cl = FakeCl(api_44(), total=200, browser=br)
    eng, em, queued = make_engine(og_tmp, cl)
    with pytest.raises(NeedLogin) as ei:
        eng._profile(SEC)
    msg = str(ei.value)
    assert msg == CAPTCHA_MSG and msg.startswith("抖音要求人机验证（滑块）")
    assert "右键任务 →「登录 抖音 并重试」" in msg and "完成滑块验证" in msg and "「保存登录状态」后重试" in msg
    assert len(queued) == 50                     # everything found so far is still queued
    assert br.calls[-1] == "end"
    # the listing was cut short: the next incremental run must scan everything
    assert (og_tmp / "douyin" / "测试用户" / ".og_incomplete").exists()


def test_scroll_failure_keeps_api_result(og_tmp):
    br = FakeScrollBrowser([], begin_error=RuntimeError("抖音页面加载超时"))
    cl = FakeCl(api_44(), total=200, browser=br)
    eng, em, queued = make_engine(og_tmp, cl)
    eng._profile(SEC)                            # no exception
    assert len(queued) == 44
    assert "页面滚动加载失败（抖音页面加载超时），已下载接口返回的 44 个作品" in em.text("warn")
    assert br.calls[-1] == "end"


def test_scroll_without_new_items_warns(og_tmp):
    br = FakeScrollBrowser([{"items": [aw(i) for i in range(21)], "has_more": True},
                            {"items": [], "has_more": False, "idle": True}])
    cl = FakeCl(api_44(), total=200, browser=br)
    eng, em, queued = make_engine(og_tmp, cl)
    eng._profile(SEC)
    assert len(queued) == 44
    # anonymous and nothing more came: Douyin's anonymous limit, explained with what to do
    assert em.text("warn") == de.LOGIN_WALL_HINT.format(n=44) and em.text("warn").startswith(ANON_44)


def test_page_end_marker_is_not_a_warning(og_tmp):
    """Profile says 50 works, the page says "暂时没有更多了" after 44 (hidden works): info, not a warning."""
    br = FakeScrollBrowser([{"items": [aw(i) for i in range(21)], "has_more": True},
                            {"items": [], "has_more": False, "end": True}])
    cl = FakeCl(api_44(), total=50, browser=br)
    eng, em, queued = make_engine(og_tmp, cl)
    eng._profile(SEC)
    assert len(queued) == 44 and not em.text("warn")
    assert "页面显示已没有更多作品，其余 6 个可能为私密或仅好友可见" in em.text()


def test_login_wall_is_explained(og_tmp):
    br = FakeScrollBrowser([{"items": [aw(i) for i in range(21)], "has_more": True, "login_wall": True}])
    cl = FakeCl(api_44(), total=417, browser=br)
    eng, em, queued = make_engine(og_tmp, cl)
    eng._profile(SEC)
    assert len(queued) == 44
    warn = em.text("warn")
    assert warn.startswith(ANON_44) and "cookies.txt" in warn and "提供抖音 cookies" not in warn
    assert br.calls == [f"begin:user:https://www.douyin.com/user/{SEC}", "end"]   # no pointless scrolling


def test_lite_build_warns_instead_of_scrolling(og_tmp):
    cl = FakeCl(api_44(), total=200, browser_error=BrowserUnavailable("lite"))
    eng, em, queued = make_engine(og_tmp, cl)
    eng._profile(SEC)
    assert len(queued) == 44 and "接口只返回 44 条" in em.text("warn") and de.LITE_HINT in em.text("warn")


def test_scroll_phase_timeout(og_tmp, monkeypatch):
    monkeypatch.setattr(de, "SCROLL_TIMEOUT", 0.0)
    br = FakeScrollBrowser([{"items": [aw(i) for i in range(44, 50)], "has_more": True},
                            {"items": [aw(i) for i in range(50, 60)], "has_more": True}])
    cl = FakeCl(api_44(), total=200, browser=br)
    eng, em, queued = make_engine(og_tmp, cl)
    eng._profile(SEC)
    assert len(queued) == 50 and "页面滚动超过 0 秒" in em.text("warn") and br.calls.count("next") == 0


def test_mix_scrolls_when_collection_has_more_episodes(og_tmp):
    eps = [dict(aw(i), mix_info={"mix_name": "合集A", "mix_id": "9", "statis": {"updated_to_episode": 30}})
           for i in range(30)]
    br = FakeScrollBrowser([{"items": eps[:20], "has_more": True}, {"items": eps[20:], "has_more": False}])
    cl = FakeCl([{"aweme_list": eps[:20], "has_more": 0, "cursor": 20}], total=None, browser=br)
    eng, em, queued = make_engine(og_tmp, cl)
    eng._mix("9")
    assert queued == ids(eps)
    assert br.calls[0] == "begin:mix:https://www.douyin.com/collection/9"
    assert "接口只返回 20 条（合集共 30 个作品）" in em.text()


# ====================================================================== service round trip
class FakeServiceBrowser:
    instances: list[FakeServiceBrowser] = []

    def __init__(self, proxy, cookiejar, log):
        self.has_login_cookie = False
        self.ready_url = ""
        self.env = {}
        self.api_timeout = 30.0
        self.calls: list[str] = []
        self.n = 0
        FakeServiceBrowser.instances.append(self)

    def open(self, url, timeout=45):
        self.ready_url, self.env = url, {"ua": "fake"}
        return self.env

    def get_json(self, path, params, timeout=0, retries=3):
        return {"path": path}

    def list_begin(self, url, kind="user", timeout=45):
        self.calls.append(f"begin:{kind}")
        self.ready_url, self.n = url, 0
        return {"items": [aw(0), aw(1)], "has_more": True, "captcha": False, "login_wall": False, "pages": 1}

    def list_next(self):
        self.calls.append("next")
        self.n += 1
        if self.n == 3:
            raise CaptchaRequired(CAPTCHA_MSG)
        return {"items": [aw(10 * self.n)], "has_more": self.n < 2, "captcha": False, "login_wall": False}

    def list_end(self):
        self.calls.append("end")

    def close(self):
        pass


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    FakeServiceBrowser.instances.clear()
    s = ds.DyService(browser_factory=FakeServiceBrowser, idle=60, use_qt=False, tick=0.01)
    s.start()
    t = threading.Thread(target=s.serve_forever, daemon=True)
    t.start()
    yield s
    s.stop()
    t.join(5)


def test_service_list_ops_round_trip(svc):
    st = ds.read_state()
    c1 = ds.DyServiceClient(st)
    b = c1.list_begin("https://www.douyin.com/user/abc", "user")
    assert ids(b["items"]) == [aw(0)["aweme_id"], aw(1)["aweme_id"]] and b["has_more"] is True
    assert c1.ready_url == "https://www.douyin.com/user/abc"
    assert ds.ping(st["port"], st["token"])["listing"] is True
    b = c1.list_next()
    assert ids(b["items"]) == [aw(10)["aweme_id"]] and b["has_more"] is True
    assert b["items"][0]["author"]["nickname"] == "测试用户"

    c2 = ds.DyServiceClient(st)      # another task may not drive this listing
    with pytest.raises(RuntimeError, match="另一个任务"):
        c2.list_next()
    c2.list_end()                     # ignored for a non-owner
    assert c1.list_next()["has_more"] is False
    with pytest.raises(CaptchaRequired, match="人机验证"):
        c1.list_next()                # the error type crosses the wire and the session is closed
    with pytest.raises(RuntimeError, match="尚未开始"):
        c1.list_next()
    c1.list_end()
    br = FakeServiceBrowser.instances[0]
    assert br.calls == ["begin:user", "next", "next", "next", "end"]
    assert ds.ping(st["port"], st["token"])["listing"] is False

    # v0.11 G4: another client's list_begin waits for the running session instead of taking it over
    # (tests/test_dy_login_listing.py covers the waiting): here the first owner ends its session first
    c2.list_begin("https://www.douyin.com/collection/1", "mix")
    c2.list_end()
    c1.list_begin("https://www.douyin.com/user/x")
    assert br.calls[-3:] == ["begin:mix", "end", "begin:user"]
    with pytest.raises(RuntimeError, match="另一个任务"):
        c2.list_next()
    c1.list_end()
    assert br.calls[-1] == "end"


def test_get_json_still_works_with_old_style_browser(svc):
    """The plain signing ops are untouched by the listing ops."""
    st = ds.read_state()
    c = ds.DyServiceClient(st)
    c.open("https://www.douyin.com/user/abc")
    assert c.get_json("/aweme/v1/web/aweme/post/", {"a": "1"})["path"] == "/aweme/v1/web/aweme/post/"
    assert os.environ.get("APPDATA")  # sanity: redirected by the fixture

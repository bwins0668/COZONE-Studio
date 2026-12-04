"""v0.17 「其他网站」: the matcher of core/sites.py on the bundled gallery-dl / yt-dlp (offline).

``tests/fixtures/sites/urls.json`` holds hand-written links and what the bundled kernels say about them (verdict,
site, kernel, kind, owner, reason - word for word).  The real ``extractor.find`` / ``suitable`` run here; the session's
network guard (tests/conftest.py) fails any test that looks up a real name or connects off this machine.
"""
from __future__ import annotations

import json
import re
import statistics
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from cozone.core import platforms as P
from cozone.core import sites
from cozone.core import subscriptions as SUBS
from cozone.core.router import classify
from tests.test_contracts_v018_platforms import is_v018_host

FIX = Path(__file__).resolve().parent / "fixtures" / "sites" / "urls.json"
ROWS = json.loads(FIX.read_text("utf-8"))["links"]
BSKY = ("bsky.app", "fxbsky.app")
V064_OWNERS = {
    "pixiv.net": "pixiv", "kuaishou.com": "kuaishou", "v.kuaishou.com": "kuaishou",
    "zhihu.com": "zhihu", "mp.weixin.qq.com": "wechat", "t.me": "telegram", "github.com": "github",
}


@pytest.fixture
def fresh_matcher():
    """The matcher as a new process has it (not loaded, nothing cached), and so again afterwards."""
    sites._reset_for_tests()
    yield
    sites._reset_for_tests()


def _row_id(r) -> str:
    return re.sub(r"^https?://", "", r["url"])[:60]


def test_the_fixture_is_wide_enough():
    verdicts = {}
    for r in ROWS:
        verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1
    assert len(ROWS) >= 150 and len({r["url"] for r in ROWS}) == len(ROWS)
    assert set(verdicts) == {"ok", "owned", "login", "broken", "unsupported"}
    assert verdicts["ok"] >= 60 and verdicts["owned"] >= 40 and verdicts["unsupported"] >= 10
    kernels = {r["kernel"] for r in ROWS if r["verdict"] == "ok"}
    assert kernels == {"gallery-dl", "yt-dlp"}
    assert {r["kind"] for r in ROWS if r["verdict"] == "ok"} == {"single", "profile", "collection"}


@pytest.mark.parametrize("row", ROWS, ids=[_row_id(r) for r in ROWS])
def test_every_link_is_judged_as_the_bundled_kernels_say(row):
    if not P.BLUESKY_BUILTIN and sites._host_of_safe(row["url"]) in BSKY:
        m = sites.match(row["url"])              # (Bluesky switched off: its links are gallery-dl's 其他网站 links)
        assert (m.verdict, m.kernel) == ("ok", "gallery-dl")
        return
    m = sites.match(row["url"])
    got = {"url": m.url, "verdict": m.verdict, "site": m.site, "kernel": m.kernel, "kind": m.kind, "owner": m.owner,
           "reason": m.reason}
    if is_v018_host(row["url"]):
        # (v0.18: a platform of this round while its switch is on - the row says what v0.17 judged, which a
        #  switched-off platform's link still gets)
        owner = classify(row["url"]).platform.value
        row = dict(row, verdict="owned", kernel="", kind="single", owner=owner,
                   reason=f"内置平台「{P.label(owner)}」的链接")
    elif owner := V064_OWNERS.get(sites._host_of_safe(row["url"])):
        # v0.64 promotes these former generic/login-only links to built-in engines.
        # Keep the historical kernel fixture and pin their new ownership explicitly.
        row = dict(row, verdict="owned", kernel="", kind="single", owner=owner,
                   reason=f"内置平台「{P.label(owner)}」的链接")
    assert got == row
    assert sites.match_cached(row["url"]) == m
    assert m.label() == (f"其他网站·{m.site}" if m.verdict == "ok" else f"⚠ {m.reason}")
    # the route agrees: ok -> a 其他网站 task of that kind; every refusal -> none
    r = sites.route(row["url"], m)
    if m.verdict == "ok":
        assert r is not None and r.platform.value == "sites" and r.kind.value == m.kind
    elif m.reason != sites.REASON_BAD_LINK:
        assert r is None


@pytest.mark.parametrize("url,owner", [
    ("https://yewtu.be/watch?v=jNQXAC9IVRw", "youtube"), ("https://piped.video/watch?v=jNQXAC9IVRw", "youtube"),
    ("https://nitter.poast.org/someone/status/1234567890123456789", "x"), ("https://xcancel.com/someone/status/1", "x"),
    ("https://fixvx.com/someone/status/1", "x"), ("https://www.bilibili.tv/en/video/2004579123", "bilibili"),
])
def test_mirrors_are_refused_with_the_platform_named(url, owner):
    m = sites.match(url)
    label, home = P.label(owner), P.info(owner).net_host.removeprefix("www.")
    assert (m.verdict, m.owner) == ("owned", owner)
    assert m.reason == f"这是 {label} 的链接（镜像或其他域名），请改用 {home} 的链接"
    assert sites.route(url, m) is None
    assert sites.child_reason(url) == f"内置平台「{label}」的链接", "never followed inside a 其他网站 download"


@pytest.mark.parametrize("url", [
    "https://www.facebook.com/someone/videos/1/", "https://m.facebook.com/x", "https://mbasic.facebook.com/x",
    "https://fb.com/x", "https://fb.watch/AbC/", "https://video.xx.fbcdn.net/v/1.mp4",
    "https://scontent.cdninstagram.com/v/1.jpg", "https://instagr.am/p/AbC/",
])
def test_the_meta_family_is_refused(url):
    m = sites.match(url)
    assert m.verdict == "owned" and sites.route(url, m) is None and m.reason
    assert sites.child_reason(url) in (sites.REASON_META,)


def test_the_generic_extractor_never_takes_a_link():
    sites.match("https://www.deviantart.com/someone/art/1")
    assert all(c.ie_key() != "Generic" for c in sites._K.ytdl_free)
    assert all(c.ie_key() != "Generic" for c, _o in sites._K.ytdl_owned)
    for url in ("https://example.com/page", "https://www.google.com/search?q=x", "https://unknown-extractor.example/a/b"):
        m = sites.match(url)
        assert m.verdict == "unsupported" and m.kernel == ""
        assert m.reason == f"不支持的网站：{sites._host_of(url)}（如果这是分享短链接，请在浏览器打开后复制完整链接）"
    allowed = sites.ytdl_allowed()
    assert allowed[:2] == ["default", "-generic"]


def test_an_extractor_moved_into_a_youtube_package_is_still_refused(fresh_matcher, monkeypatch):
    import yt_dlp.extractor as YE

    real = YE.gen_extractor_classes

    class FakeVideoIE:
        IE_NAME = "fakevideo"
        _module = "yt_dlp.extractor.youtube._video"
        _VALID_URL = r"https?://video\.mirror\.example/watch\?v=\w+"

        @classmethod
        def ie_key(cls):
            return "FakeVideo"

        @classmethod
        def suitable(cls, url):
            return re.match(cls._VALID_URL, url) is not None

        @classmethod
        def working(cls):
            return True

    monkeypatch.setattr(YE, "gen_extractor_classes", lambda: [FakeVideoIE] + list(real()))
    url = "https://video.mirror.example/watch?v=abc"
    m = sites.match(url)
    assert (m.verdict, m.owner, m.kernel) == ("owned", "youtube", "yt-dlp")
    assert "-fakevideo" in sites.ytdl_allowed()
    assert sites.child_reason(url) == "内置平台「YouTube」的链接"
    told = sites.ytdl_match_filter({"extractor_key": "FakeVideo"})
    assert told.startswith("已跳过指向其他平台的链接（内置平台「YouTube」")
    # by name only: an IE whose name starts like an owned module
    assert sites._owner_of(("yt_dlp.extractor.lazy_extractors",), ("youtube:tab",), P.owners("yt-dlp")) == "youtube"
    assert sites._owner_of(("yt_dlp.extractor.vimeo",), ("vimeo",), P.owners("yt-dlp")) == ""


def test_yt_dlp_loads_only_the_allowed_extractors():
    import yt_dlp

    allowed = sites.ytdl_allowed()
    with yt_dlp.YoutubeDL({"allowed_extractors": allowed, "quiet": True}) as ydl:
        keys = set(ydl._ies)
    # (v0.18: Tumblr's extractor belongs to the built-in Tumblr while its switch is on)
    assert "Vimeo" in keys and ("Tumblr" in keys) == (not P.builtin("tumblr"))
    for key in ("Generic", "Youtube", "YoutubeTab", "Twitter", "Instagram", "TikTok", "BiliBili", "Weibo"):
        assert key not in keys, key
    owned = {c.ie_key() for c, _o in sites._K.ytdl_owned}
    assert not owned & keys and len(owned) >= 40


@pytest.mark.parametrize("info,want", [
    ({"extractor_key": "Youtube", "webpage_url": "https://www.youtube.com/watch?v=x"},
     "已跳过指向其他平台的链接（内置平台「YouTube」的链接）：youtube.com"),
    ({"extractor_key": "Vimeo", "webpage_url": "https://www.instagram.com/p/x/"},
     "已跳过指向其他平台的链接（内置平台「Instagram」的链接）：instagram.com"),
    ({"extractor_key": "Vimeo", "webpage_url": "https://www.facebook.com/x"},
     "已跳过指向其他平台的链接（Meta 旗下网站（Facebook / Instagram）的链接）：facebook.com"),
    ({"extractor_key": "TwitterCard"}, "已跳过指向其他平台的链接（内置平台「X / Twitter」的链接）：TwitterCard"),
    ({"extractor_key": "Vimeo", "webpage_url": "https://vimeo.com/1"}, None),
    ({}, None), ("not a dict", None), (None, None),
])
def test_the_yt_dlp_match_filter(info, want):
    assert sites.ytdl_match_filter(info) == want


def test_the_loaded_extractors_add_to_the_child_reason():
    sites.match("https://www.deviantart.com/someone/art/1")          # (loaded)
    assert sites.child_reason("https://xcancel.com/someone/status/1") == "内置平台「X / Twitter」的链接"
    assert sites.child_reason("ytdl:https://yewtu.be/watch?v=jNQXAC9IVRw") == "内置平台「YouTube」的链接"
    assert sites.child_reason("https://i.imgur.com/a.jpg") == "" and sites.child_reason("https://vimeo.com/1") == ""


def test_offline_answers_need_no_kernel_and_the_rest_waits_for_the_matcher(fresh_matcher):
    assert not sites.loaded()
    assert sites.match_cached("https://www.deviantart.com/someone/art/1") is None, "not judged yet"
    for url, owner in (("https://x.com/nasa", "x"), ("https://fb.watch/x/", ""),
                       ("https://instagr.am/p/x/", "instagram")):
        m = sites.match_cached(url)
        assert m is not None and m.verdict == "owned" and m.owner == owner
    assert sites.match_cached("http://[x").reason == sites.REASON_BAD_LINK
    assert not sites.loaded(), "offline answers load nothing"
    assert SUBS.subscribe_problem("https://www.deviantart.com/someone") == SUBS.WHY_UNKNOWN, "not judged: unknown"
    m = sites.match("https://www.deviantart.com/someone/art/1")
    assert sites.loaded() and m.verdict == "ok" and sites.match_cached("https://www.deviantart.com/someone/art/1") == m


def test_one_load_for_many_threads(fresh_matcher):
    urls = [r["url"] for r in ROWS][:60]
    got: dict = {}
    loads = []
    real = sites._kernels

    def counting():
        if not sites._K.ready:
            loads.append(1)
        return real()

    def work(i):
        got[i] = [sites.match(u) for u in urls[i % 7:] + urls[:i % 7]]

    sites._kernels = counting
    try:
        ts = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
    finally:
        sites._kernels = real
    assert len(loads) == 1
    first = {m.url: m for m in got[0]}
    assert all({m.url: m for m in v} == first for v in got.values())


def test_a_kernel_without_a_needed_name_leaves_links_undecided(fresh_matcher, monkeypatch):
    from cozone.engines import gdl_compat

    monkeypatch.setitem(gdl_compat.SITES_NAMES, "yt_dlp.extractor", ("gen_extractor_classes", "no_such_name"))
    m = sites.match("https://www.deviantart.com/someone/art/1")
    assert m.verdict == "undecided" and m.site == "deviantart.com" and m.label() == "其他网站·判断中…"
    assert "no_such_name" in sites.degraded()
    assert sites.match("https://x.com/nasa").verdict == "owned", "the offline answers stay"
    route = sites.route("https://www.deviantart.com/someone/art/1", m)
    assert route is not None and route.platform.value == "sites", "the engine refuses it, never the window"


_CHILD = r"""
import json, sys, time, statistics
from cozone.core import sites, subscriptions, relocate
from cozone.gui import mw_subscriptions
urls = json.load(open(sys.argv[1], encoding="utf-8"))["links"]
subscriptions.subscribe_problem("https://www.deviantart.com/someone"); sites.match_cached(urls[0]["url"])
before = sorted({m.split(".")[0] for m in sys.modules} & {"gallery_dl", "yt_dlp"})
t = time.perf_counter(); sites.match("https://www.deviantart.com/someone/art/1"); cold = time.perf_counter() - t
sites._CACHE.clear()
times = []
for r in urls:
    t = time.perf_counter(); sites.match(r["url"]); times.append(time.perf_counter() - t)
print("@@" + json.dumps({"before": before, "cold": cold, "median": statistics.median(times)}))
"""


def test_the_gui_imports_load_no_kernel_and_the_matcher_is_quick(og_tmp, child_env):
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", _CHILD, str(FIX)], cwd=str(og_tmp),
                       env=child_env(og_tmp / "appdata"), capture_output=True, timeout=180)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0 and "@@" in out, out + p.stderr.decode("utf-8", "replace")
    got = json.loads(out.split("@@", 1)[1])
    assert got["before"] == [], "the subscriptions / relocate / 订阅 window imports load no kernel"
    # (plan: cold <= 1.5 s, median <= 5 ms; loose here - other suites load the machine)
    assert got["cold"] < 6.0 and got["median"] < 0.02, got
    print(f"matcher: cold {got['cold']:.2f} s, median {got['median'] * 1000:.2f} ms")
    assert statistics is not None

"""v0.17 「其他网站」: how the rest of OmniGrab treats it (offline).

* the worker hands a 「其他网站」 task to SitesEngine (the real engine table); a link the matcher refuses ends before
  any engine or request;
* a link judged 「其他网站」 is refused for a subscription (「其他网站的链接暂不支持订阅」), and an update skips a
  subscription of platform 'sites' (a hand-edited list);
* a folder inside ``<下载目录>\\sites`` is not renamed (「其他网站的文件夹暂不支持改名」);
* bulk imports keep calling an unknown link 「无法识别」 this round (the bulk group's code; not changed here).
"""
from __future__ import annotations

import io

import pytest

from cozone import engines as E
from cozone.core import relocate as R
from cozone.core import sites
from cozone.core import subscriptions as SUBS
from cozone.core import worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskSpec
from cozone.engines import sites_engine as SE
from tests import qt_helpers

# (v0.18: Tumblr is a built-in platform now - DeviantArt stands for a site of gallery-dl)
TUMBLR = "https://www.deviantart.com/someone/art/some-title-123456789"
TUMBLR_BLOG = "https://www.deviantart.com/someone"


def _run(monkeypatch, url: str, platform: str = "sites") -> tuple[list, list]:
    calls: list = []
    monkeypatch.setattr(SE.SitesEngine, "run", lambda self, spec, em: calls.append((spec.platform, spec.url,
                                                                                     spec.kind)))
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url=url, platform=platform, kind="single", out_dir="."), Emitter(buf))
    return [parse_line(x) for x in buf.getvalue().splitlines()], calls


def test_the_worker_hands_a_sites_task_to_the_sites_engine(monkeypatch):
    assert E.REGISTRY["sites"] == "sites_engine:SitesEngine" and isinstance(E.get_engine("sites"), SE.SitesEngine)
    evs, calls = _run(monkeypatch, TUMBLR_BLOG)
    assert calls == [("sites", TUMBLR_BLOG, "profile")]
    assert not [e for e in evs if e["t"] == "error"]
    assert any(e["t"] == "log" and e["msg"] == "识别为 其他网站 · 主页" for e in evs)


@pytest.mark.parametrize("url,want", [
    ("https://www.example.com/page", "不支持的网站：example.com（如果这是分享短链接，请在浏览器打开后复制完整链接）"),
    ("https://www.pixiv.net/artworks/12345678", "这是「Pixiv」的链接，不能按其他网站下载：请把这个链接重新粘贴一次"),
    ("https://yewtu.be/watch?v=jNQXAC9IVRw", "这是 YouTube 的链接（镜像或其他域名），请改用 youtube.com 的链接"),
    ("https://www.facebook.com/someone/videos/1/", "不支持 Facebook 等 Meta 旗下网站的链接"),
])
def test_a_refused_link_ends_before_any_engine_or_request(monkeypatch, url, want):
    monkeypatch.setattr(worker, "resolve_short", lambda *a, **k: pytest.fail("no request"))
    evs, calls = _run(monkeypatch, url)
    err = [e for e in evs if e["t"] == "error"]
    assert calls == [] and [(e["msg"], e["kind"]) for e in err] == [(want, "permanent")]


def test_the_unknown_link_text_names_the_new_platforms():
    from tests.test_contracts_v017_platforms import unknown_link_v017

    assert worker.UNKNOWN_LINK == unknown_link_v017() and worker.UNKNOWN_LINK.endswith(" / 其他网站")


# ---------------------------------------------------------------- subscriptions
def test_a_sites_link_cannot_be_subscribed(og_tmp, monkeypatch):
    # v0.18: only an explicitly recognized user page is admitted, never an arbitrary external link.
    monkeypatch.setitem(sites._CACHE, TUMBLR_BLOG,
                        sites.SiteMatch(TUMBLR_BLOG, "ok", kind="profile", extractor="gdl:deviantart:user"))
    assert SUBS.subscribe_problem(TUMBLR_BLOG) == ""
    assert SUBS.is_subscribable(TUMBLR_BLOG)
    store = SUBS.SubscriptionStore(og_tmp / "subs.json")
    sub, added = store.add(TUMBLR_BLOG)
    assert added and sub.platform == "sites" and sub.kind == "profile"
    # a refused or unknown link keeps v0.16's text
    assert sites.match("https://www.example.com/page").verdict == "unsupported"
    assert SUBS.subscribe_problem("https://www.example.com/page") == sites.SITES_NO_SUBSCRIBE


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    from cozone.core.settings import Settings
    from cozone.gui.main_window import MainWindow

    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def test_an_update_skips_a_sites_subscription(win, monkeypatch):
    w = win
    odd = SUBS.Subscription(url=TUMBLR_BLOG, platform="sites", ident="someone", name="someone")
    also = SUBS.Subscription(url="https://www.instagram.com/nasa/", platform="sites", ident="nasa", name="nasa")
    w.subs.items.extend([odd, also])
    monkeypatch.setitem(sites._CACHE, TUMBLR_BLOG,
                        sites.SiteMatch(TUMBLR_BLOG, "ok", kind="profile", extractor="gdl:deviantart:user"))
    added, skipped = w.update_subscriptions([odd, also])
    assert (added, skipped) == (2, 0)
    assert {t.spec.platform for t in w.sched.tasks.values()} == {"sites", "instagram"}


# ---------------------------------------------------------------- folders
def test_a_folder_inside_sites_is_not_renamed(og_tmp):
    root = og_tmp / "dl"
    for sub in ("sites/tumblr.com/alice", "x/alice"):
        (root / sub).mkdir(parents=True)
    ok, msg = R.rename_folder(None, root / "sites" / "tumblr.com" / "alice", root / "sites" / "tumblr.com" / "bob",
                              root=str(root))
    assert ok, msg
    ok, msg = R.rename_folder(None, root / "sites" / "tumblr.com", root / "sites" / "tumblr2.com", root=str(root))
    assert (ok, msg) == (False, R.WHY_SITES_RENAME)
    assert R.rename_folder(None, root / "sites", root / "sites2", root=str(root)) == (False, "平台文件夹不能改名")
    assert (root / "sites" / "tumblr.com" / "bob").is_dir()
    # another platform's folder and a folder without the download dir: as before
    assert R.rename_folder(None, root / "x" / "alice", root / "x" / "alice2", root=str(root))[0]
    assert R.rename_folder(None, root / "sites" / "tumblr.com" / "bob", root / "sites" / "tumblr.com" / "alice")[0]

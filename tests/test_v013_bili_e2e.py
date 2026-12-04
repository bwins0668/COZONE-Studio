"""v0.13 G1 end to end: B站 图文 through the app's own chain - an offscreen MainWindow -> the real Scheduler -> the
``--worker`` subprocess -> the B站 engine -> the library - on the fake sites of tests/test_v012_e2e_sites.py (the
worker children refuse any other network; the harness is test_v012_e2e_folders.World).

* an automatic subscription update downloads the videos and then the 图文: 「新」 and the task's counts include the
  图文, the library pairs a live photo's motion part with its still (the viewer's page plays it), the next update asks
  for one 图文 list page and no detail
* subscribing the 图文 page stores the works page: the works page is 已订阅 (and the other way round), its update gets
  videos + 图文; a pasted 图文 page (a one-off task) downloads the 图文 only
* the upgrade batch of 10 B站 subscriptions with 25 older 图文 each: every detail request of the batch stays within the
  day's quota (``OG_BILI_OPUS_DAY``), a second batch that day asks for none; on a new day one refusal (412) cools B站
  down and stops the backfill for the rest of the day, while a new 图文 still comes
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

import test_v012_e2e_sites as SITES
from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.router import classify
from cozone.core.scheduler import DONE
from cozone.engines import accounts, bili_opus, common
from cozone.engines import bilibili_engine as BLE
from test_v012_e2e_folders import World, log_text, media
from tests import qt_helpers

MID, UP = "528182630", "叨叨冯聊音乐"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    accounts._reset_for_tests()
    wd = World(og_tmp, fresh_appdata, monkeypatch)
    yield wd
    wd.stop()
    wd.no_network()
    accounts._reset_for_tests()


def stem(post: dict) -> str:
    return f"{common.day_str(post['pubdate'])}_{post['id']}"


def requests_of(log: Path, what: str = "") -> list[tuple]:
    """The 图文 requests the worker children sent: ``("feed", mid, offset or "-")`` / ``("detail", id)`` /
    ``("page", id)``; ``what``: only those."""
    try:
        lines = log.read_text("utf-8").splitlines()
    except OSError:
        return []
    out = [tuple(ln.split()[1:]) for ln in lines if len(ln.split()) >= 3]
    return [r for r in out if not what or r[0] == what]


def detail_ids(log: Path) -> list[str]:
    return [r[1] for r in requests_of(log, "detail")]


def pump(pred, timeout: float = 60.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_an_automatic_update_downloads_the_opus_marks_them_new_and_pairs_live_photos(world, og_tmp):
    site = world.site
    site.bili_up(MID, UP, SITES.videos("o1", 2))
    posts = site.bili_opus(MID, SITES.opus_posts("o1", 3, pics=2, live=1))
    log = og_tmp / "req.txt"
    site.data["bilibili"]["reqlog"] = str(log)
    site.save()
    w = world.start()
    w.s.captions = True
    sub, _ = w.subs.add(f"https://space.bilibili.com/{MID}")
    (t,) = world.update([sub])
    assert t.status == DONE and not t.incomplete, t.message
    folder = world.out / "bilibili" / UP
    names = set(media(folder))
    for p in posts:
        s = stem(p)
        assert {f"{s}_1.jpg", f"{s}_2.jpg", f"{s}_2_live.mp4", f"{s}.txt"} <= names, sorted(names)
    assert (folder / bili_opus.LEDGER_FILE).is_file() and not (folder / common.INCOMPLETE_FILE).exists()
    assert (t.ok, t.side_ok, t.fail) == (2 + 9, 9, 0), "the task's result counts the 图文"
    assert t.message.startswith("完成：新下载 11")
    assert (sub.last_new, sub.last_outcome) == (11, "ok"), "上次新增 counts the 图文 files"
    lib = w.library
    assert lib.new_counts() == {sub.key: 5}, "2 videos + 3 图文, every one 「新」"
    item = next(i for i in lib.item_ids() if lib.row(i)["work_id"] == posts[0]["id"])
    row = lib.row(item)
    assert row["is_new"] and posts[0]["text"] in row["caption"], "the 文案 is the library's (searchable) text"
    from cozone.gui.viewer import build_pages

    s0 = stem(posts[0])
    pages = build_pages(lib.files_of(item))
    assert [Path(p["path"]).name for p in pages] == [f"{s0}_1.jpg", f"{s0}_2.jpg"]
    assert pages[0]["live"] is None and Path(pages[1]["live"]).name == f"{s0}_2_live.mp4", "the live photo plays"
    assert detail_ids(log) == [p["id"] for p in posts]
    # the next update: nothing new - one list page, no detail, no file
    n = len(requests_of(log))
    (t2,) = world.update([sub])
    assert t2.status == DONE and t2.ok == 0 and requests_of(log)[n:] == [("feed", MID, "-")], requests_of(log)[n:]
    assert "图文" not in t2.message


def test_the_opus_page_subscribes_as_the_works_page_both_ways(world, og_tmp):
    site = world.site
    site.bili_up(MID, UP, SITES.videos("o2", 2))
    posts = site.bili_opus(MID, SITES.opus_posts("o2", 2, pics=1))
    site.bili_up("2", "另一位", SITES.videos("o2b", 1))
    other = site.bili_opus("2", SITES.opus_posts("o2b", 1, pics=1))
    w = world.start()
    sub, created = w.subs.add(f"https://space.bilibili.com/{MID}/upload/opus")
    assert created and sub.url == f"https://space.bilibili.com/{MID}" and sub.key == f"bilibili:profile:{MID}"
    again, created = w.subs.add(f"https://space.bilibili.com/{MID}")
    assert again is sub and not created, "the works page is 已订阅"
    (t,) = world.update([sub])
    assert t.status == DONE, t.message
    names = media(world.out / "bilibili" / UP)
    assert len([n for n in names if n.endswith(".mp4")]) == 2, "the videos too: the subscription is the works page"
    assert {f"{stem(p)}_1.jpg" for p in posts} <= set(names)
    # the other way round
    sub2, created = w.subs.add("https://space.bilibili.com/2")
    again2, created2 = w.subs.add("https://space.bilibili.com/2/upload/opus")
    assert created and again2 is sub2 and not created2 and len(w.subs) == 2
    # a pasted 图文 page is a one-off task of the 图文 only
    r = classify("https://space.bilibili.com/2/upload/opus")
    st = w.sched.add(TaskSpec(url=r.url, platform="bilibili", kind=r.kind.value, out_dir=w.s.out_dir,
                              options=w._options("bilibili", w.s.stop_on_existing, True, True)))
    assert pump(lambda: not st.unfinished, 90), (st.status, st.message)
    assert st.status == DONE, st.message
    assert media(world.out / "bilibili" / "另一位") == [f"{stem(other[0])}_1.jpg"], "no video from the 图文 page"


def _many_ups(world, og_tmp, n_ups: int, n_posts: int) -> tuple[list, Path]:
    site = world.site
    ups = [(str(3000 + k), f"UP{k}") for k in range(n_ups)]
    for mid, name in ups:
        site.bili_up(mid, name, SITES.videos(f"q{mid}", 1))
        site.bili_opus(mid, SITES.opus_posts(f"q{mid}", n_posts, pics=1))
    log = og_tmp / "req.txt"
    site.data["bilibili"]["reqlog"] = str(log)
    site.save()
    return ups, log


def test_the_upgrade_batch_of_ten_subscriptions_stays_within_the_days_quota(world, og_tmp, monkeypatch):
    """After the upgrade every B站 subscription has older 图文: the first automatic batch (three B站 workers at a time,
    as configured) asks for no more details than the day's quota all together, and (v0.13 integration O4) every UP主
    has the top of his newest page on record after it - one list request each, whatever the quota allowed.  A second
    batch that day asks for no older 图文: one list page per UP主, and the new 图文 of an UP主 who got none of the
    quota comes at once."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "40")
    ups, log = _many_ups(world, og_tmp, 10, 25)
    w = world.start()
    assert w.s.limits["bilibili"] == 3
    subs = [w.subs.add(f"https://space.bilibili.com/{mid}")[0] for mid, _ in ups]
    tasks = world.update(subs, timeout=240)
    assert [t.status for t in tasks] == [DONE] * 10, [(t.spec.url, t.message) for t in tasks]
    assert len(detail_ids(log)) == 40, "every detail of the batch within the day's quota"
    qfile = world.appdir / bili_opus.QUOTA_FILE
    assert json.loads(qfile.read_text("utf-8"))["used"] == 40
    # (v0.13 final review: the shared quota is first come first served - why they wait, never 「明天」)
    used = BLE.OPUS_DAY_USED.format(limit=40) + "："
    later = [t for t in tasks if used + "图文还有更早的，以后接着补" in log_text(t)]
    assert later, "the UP主 left without their older 图文 hear when they come"
    waiting = [t for t in tasks if used + BLE.OPUS_NO_BUDGET.format(when="以后") in log_text(t)]
    assert all(len([n for n in media(world.out / "bilibili" / name) if n.endswith(".mp4")]) == 1 for _, name in ups)
    assert not any(t.incomplete for t in tasks), "the video part is not slowed or cut by the 图文"
    leds = {mid: bili_opus.Ledger(world.out / "bilibili" / name) for mid, name in ups}
    first = {mid: SITES.opus_posts(f"q{mid}", 25, pics=1)[0]["id"] for mid, _ in ups}
    assert {mid: led.top for mid, led in leds.items()} == first, "every UP主's newest 图文 on record"
    assert waiting and len(later) + len(waiting) + sum(led.end for led in leds.values()) == 10
    assert 10 <= len(requests_of(log, "feed")) <= 12, "page 1 each (page 2 for those who got more than 20)"
    # a second batch the same day: no older 图文; one list page for each UP主 - and the new 图文 of an UP主 of whom
    # nothing is downloaded yet comes at once (new ones are never held by the quota)
    mid9, name9 = next((mid, name) for mid, name in ups if not leds[mid].entries)
    new = SITES.opus_posts(f"q{mid9}", 1, start=25, pics=1)
    world.site.data["bilibili"]["opus"][mid9] = new + world.site.data["bilibili"]["opus"][mid9]
    world.site.save()
    n0, f0 = len(detail_ids(log)), len(requests_of(log, "feed"))
    world.update(subs, timeout=240)
    assert detail_ids(log)[n0:] == [new[0]["id"]] and len(requests_of(log, "feed")) == f0 + 10
    assert f"{stem(new[0])}_1.jpg" in media(world.out / "bilibili" / name9)
    assert json.loads(qfile.read_text("utf-8"))["used"] == 40


def test_one_refusal_stops_the_backfill_for_the_day_while_a_new_opus_still_comes(world, og_tmp, monkeypatch):
    """One B站 task at a time (a known order of the requests): on a new day UP9's first older 图文 is refused (412):
    that task cools B站 down and stops the backfill for the day - the other UP主 ask for no older 图文 - while UP0's
    new 图文 is still fetched.  Every task ends DONE, none 「不完整」."""
    monkeypatch.setenv(bili_opus.ENV_DAY, "8")
    monkeypatch.setattr(S, "RATE_WAIT_MAX", 1.0)        # (a refusal's 120 s cooldown: 1 s here)
    monkeypatch.setattr(S, "RETRY_DELAY", 0.05)         # (the throttle's gap between two starts)
    ups, log = _many_ups(world, og_tmp, 10, 5)
    w = world.start()
    w.s.limits = dict(w.s.limits, bilibili=1)
    subs = [w.subs.add(f"https://space.bilibili.com/{mid}")[0] for mid, _ in ups]
    world.update(subs, timeout=240)                     # UP0 gets its 5, UP1 3 of 5, the others none
    leds = [bili_opus.Ledger(world.out / "bilibili" / name) for _, name in ups]
    assert [len(led.entries) for led in leds] == [5, 3] + [0] * 8 and len(detail_ids(log)) == 8
    assert all(led.top for led in leds), "(O4) every UP主's newest 图文 is on record after his first update"
    qfile = world.appdir / bili_opus.QUOTA_FILE
    st = json.loads(qfile.read_text("utf-8"))
    qfile.write_text(json.dumps(dict(st, used=0, stopped=False)), "utf-8")      # (the next day)
    site, n0 = world.site, len(detail_ids(log))
    new = SITES.opus_posts(f"q{ups[0][0]}", 1, start=5, pics=1)
    site.data["bilibili"]["opus"][ups[0][0]] = new + site.data["bilibili"]["opus"][ups[0][0]]
    site.data["bilibili"]["opus_refuse_at"] = [n0 + 1]
    site.save()
    tasks = world.update(list(reversed(subs)), timeout=240)     # UP9 first: its first older 图文 is refused
    assert [t.status for t in tasks] == [DONE] * 10 and not any(t.incomplete for t in tasks)
    first_up9 = site.data["bilibili"]["opus"][ups[-1][0]][0]["id"]
    assert detail_ids(log)[n0:] == [first_up9, new[0]["id"]], "after the refusal: the new 图文, no older one"
    assert json.loads(qfile.read_text("utf-8"))["stopped"] is True
    cut = [t for t in tasks if "B站风控拦截了图文请求" in log_text(t)]
    assert [t.spec.url for t in cut] == [subs[-1].url] and "今天不再补更早的图文" in log_text(cut[0])
    assert f"{stem(new[0])}_1.jpg" in media(world.out / "bilibili" / ups[0][1])

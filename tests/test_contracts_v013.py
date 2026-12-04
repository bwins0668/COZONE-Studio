"""v0.13 contract step, offline.

C1, the link table (the router's own table of 112 link shapes: test_route_table_v013.py):
* subscribing a B站 UP主's 图文 page (space/<mid>/upload/opus) or 动态 page (/dynamic) stores the works page
  https://space.bilibili.com/<mid> (``subscriptions.subscription_url``), in add and in 修改链接, so an update downloads
  what the subscription's own 图片 / 视频 choice says; the 图文 page after the works page, or the other way round, is
  the same subscription (「已在列表中」 in the 订阅 window, 「已在订阅中」 on 右键「加入订阅」);
* the one-time link migration (``key_version`` 2: ``subscriptions.migrate_links``, run first by
  ``migrate_legacy_keys``) on subscriptions.json files in the 69745f2 (v0.12.0) shape and in the v0.11 shape (no
  key_version): X 精选 / 文章 / 超级关注, Threads 转发 / 回复 and TikTok 直播 subscriptions get the account's own link,
  B站 动态 / 图文 ones the works page and a clean run record (each update since v0.11 ended 「暂不支持」); the key,
  name, own settings, the other run records and the library's 「新」 stay; one log line each; once; without a
  library too; the main window runs it at start, before any update;
* the input preview marks a pasted link of a refused list: 「X / Twitter·主页（喜欢，不支持）」.

C2, event signals (the real Emitter, common.finish_listing / settle_listings, the real worker around a fake engine,
the real Scheduler._run / _finish on the events it wrote):
* side files (``Emitter.side()`` / ``file(…, listing=False)``, a real MediaDownloader on it): counted, indexed, never in
  failed / folders / saved_folders / local_folders; a failing 图文 image leaves the video listing's .og_incomplete
  byte-identical (plan013_critic/p1_opus_fail_marker.py: without the flag it turned 「failed」); a full disk on a side
  file still stops the task, which waits at the disk gate;
* settled (``Emitter.settled``): the scheduler's side_ok / settled_ok / cut_short; 取消 / 暂停 / the watchdog / exit
  after it never mark the settled folder, before it they mark it as before; an exit after it re-queues the task without
  a full scan (as 暂停 / 取消; the watchdog's retry still scans everything once); the counters persist like ``ok``;
* rate_cut (``Emitter.rate_cut``): the scheduler's rate_limited event with ``cut``, the same cooldown / throttle /
  watchdog grace as a plain one; common.listing_interrupted sends it for a rate limit that cut a listing with works
  (plan013_unattended/absorbed_cut.py against the event), never otherwise, and works with doubles without it.
C4, deleted originals (``base.secondary_deleted``): IGNORE_DELETED on and off, .og_deleted.txt byte-identical, one
log line per task, a single task through the real worker brings back the pasted work only.
"""
from __future__ import annotations

import errno
import inspect
import io
import json
import logging
import re
import threading
import time
from dataclasses import fields, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cozone.core import scheduler as SM
from cozone.core import subscriptions as SUBS
from cozone.core import worker
from cozone.core.errors import DiskFullError, LocalError, NeedLoginError, RateLimitedError, TransientError
from cozone.core.events import RATE_CUT_WAIT, Emitter, SideEmitter, folder_key, parse_line
from cozone.core.library import Library
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.router import classify
from cozone.core.subscriptions import Subscription, SubscriptionStore
from cozone.core.task_state import TaskState
from cozone.engines import base, common
from tests import qt_helpers

UP2, UP3 = "https://space.bilibili.com/2", "https://space.bilibili.com/3"
REWRITTEN = "链接已改为作品页"                         # (the migration's log line)


# ====================================================================== C1: what a subscription stores
def test_bili_opus_and_dynamic_pages_are_subscribed_as_the_works_page(og_tmp):
    store = SubscriptionStore(og_tmp / "subs.json")
    sub, created = store.add(UP2 + "/upload/opus", "画师")
    assert created and (sub.url, sub.ident, sub.kind, sub.name, sub.key) == (UP2, "2", "profile", "画师",
                                                                              "bilibili:profile:2")
    assert sub.key_version == SUBS.KEY_VERSION == 2
    # every page of the UP主, in any order: the one subscription, still the works page
    for u in (UP2, UP2 + "/dynamic", "https://m.bilibili.com/space/2", UP2 + "/upload/video", UP2 + "/upload/opus"):
        assert store.add(u) == (sub, False), u
    assert sub.url == UP2 and len(store) == 1
    other, created = store.add(UP3)
    assert created and store.add(UP3 + "/upload/opus") == (other, False) and other.url == UP3
    for page in ("https://space.bilibili.com/4/dynamic", "https://m.bilibili.com/space/5"):
        assert store.add(page)[1]
    assert [d["url"] for d in json.loads(store.path.read_text("utf-8"))] == [
        UP2, UP3, "https://space.bilibili.com/4", "https://space.bilibili.com/5"]
    # a one-off task keeps the 图文 page (the worker hands the engine Route.url)
    assert classify(UP2 + "/upload/opus").url == UP2 + "/upload/opus"
    assert SUBS.subscription_url(UP2 + "/upload/opus") == SUBS.subscription_url(UP2 + "/dynamic") == UP2
    assert SUBS.subscription_url("https://x.com/nasa/media") == "https://x.com/nasa/media"


def test_relink_to_an_opus_or_dynamic_page_stores_the_works_page(og_tmp):
    store = SubscriptionStore(og_tmp / "subs.json")
    a, _ = store.add(UP2 + "/upload/video", "A")
    assert a.url == UP2 + "/upload/video", "other pages of the UP主 are kept as they were"
    assert store.relink(a, UP2 + "/upload/opus") == ("bilibili:profile:2", "") and (a.url, a.name) == (UP2, "A")
    # another UP主: its id, still its works page
    assert store.relink(a, UP3 + "/dynamic") == ("bilibili:profile:2", "")
    assert (a.url, a.ident, a.key, a.name) == (UP3, "3", "bilibili:profile:3", "A")
    b, _ = store.add(UP2)
    assert store.relink_problem(a, UP2 + "/upload/opus") == SUBS.WHY_RELINK_TAKEN.format(name=b.name)
    x, _ = store.add("https://x.com/nasa")
    assert store.relink_problem(x, "https://x.com/nasa/highlights") == "暂不支持订阅「精选」列表，只能订阅作品页"
    assert store.add("https://x.com/nasa/highlights") == (None, False)
    assert json.loads(store.path.read_text("utf-8"))[0]["url"] == UP3


# ====================================================================== C1: the one-time link migration
# Subscription's fields at 69745f2 (asdict order): a v0.12.0 subscriptions.json entry has exactly these
V012_KEYS = ("url", "platform", "ident", "name", "kind", "added", "last_run", "last_new", "last_ok", "fail_streak",
             "last_error_kind", "last_error", "images", "videos", "max_height", "max_items", "captions",
             "last_outcome", "name_auto", "paused", "interval_hours", "last_check", "notify", "alert_kind",
             "alert_at", "local_at", "local_error", "key_version")
T0 = 1_780_000_000.0
BL_DYN_ERR = "暂不支持下载哔哩哔哩的「动态」列表，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）"
BL_OPUS_ERR = "暂不支持下载哔哩哔哩的「图文」列表，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）"
FAILED_TAB = {"last_run": T0 + 50, "last_ok": False, "fail_streak": 7, "last_error_kind": "unsupported",
              "last_outcome": "failed", "alert_kind": "unsupported", "alert_at": T0 + 40}
CLEAN = {"last_run": 0.0, "last_ok": True, "fail_streak": 0, "last_error_kind": "", "last_error": "",
         "last_outcome": ""}


def v012(url: str, platform: str, ident: str, **over) -> dict:
    """One subscription as 69745f2 saved it."""
    d = {"url": url, "platform": platform, "ident": ident, "name": ident, "kind": "profile", "added": T0,
         "last_run": T0 + 100, "last_new": 3, "last_ok": True, "fail_streak": 0, "last_error_kind": "",
         "last_error": "", "images": None, "videos": None, "max_height": None, "max_items": None, "captions": None,
         "last_outcome": "ok", "name_auto": False, "paused": False, "interval_hours": 0, "last_check": T0 + 90,
         "notify": True, "alert_kind": "", "alert_at": 0.0, "local_at": 0.0, "local_error": "", "key_version": 1}
    d.update(over)
    assert tuple(d) == V012_KEYS
    return d


# (entry, the link it takes, run record cleared)
V012_FILE = [
    (v012("https://x.com/NASA/highlights", "x", "NASA", name="NASA 官方", images=True, videos=False,
          max_items=50, captions=True, interval_hours=6, notify=False), "https://x.com/NASA", False),
    (v012("https://twitter.com/sciguy/articles", "x", "sciguy", max_height=720), "https://twitter.com/sciguy",
     False),
    (v012("https://x.com/fan/superfollows", "x", "fan", name_auto=True), "https://x.com/fan", False),
    (v012("https://www.threads.net/@zuck/replies", "threads", "zuck", last_ok=False, fail_streak=2,
          last_error_kind="rate_limited", last_error="HTTP 429", last_outcome="failed"),
     "https://www.threads.net/@zuck", False),
    (v012("https://www.threads.com/@mosseri/reposts", "threads", "mosseri", paused=True),
     "https://www.threads.com/@mosseri", False),
    (v012("https://www.tiktok.com/@scout2015/live?lang=en", "tiktok", "scout2015"),
     "https://www.tiktok.com/@scout2015", False),
    (v012(UP2 + "/dynamic", "bilibili", "2", name="某UP", last_error=BL_DYN_ERR, **FAILED_TAB), UP2, True),
    (v012(UP3 + "/upload/opus", "bilibili", "3", paused=True, last_error=BL_OPUS_ERR, **FAILED_TAB), UP3, True),
    # not migrated: refused since v0.11, newly refused (they end 「暂不支持」 as v0.11 did), or no tab at all
    (v012("https://x.com/nasa2/likes", "x", "nasa2", last_error="暂不支持…", **FAILED_TAB), None, False),
    (v012("https://weibo.com/fav", "weibo", "fav"), None, False),
    (v012("https://www.douyin.com/user/self", "douyin", "self", last_ok=False, fail_streak=4,
          last_error_kind="permanent", last_error="无法识别抖音作品/用户/合集", last_outcome="failed"), None, False),
    (v012("https://space.bilibili.com/4/favlist?fid=opus", "bilibili", "4", kind="collection"), None, False),
    (v012("https://space.bilibili.com/5/lists/111?type=season", "bilibili", "5", kind="collection"), None, False),
    (v012("https://www.instagram.com/nasa/", "instagram", "nasa"), None, False),
    (v012("https://x.com/nasa3/media", "x", "nasa3"), None, False),
    (v012("https://space.bilibili.com/6/upload/video", "bilibili", "6"), None, False),
]


def _migrated(entries, version: int = SUBS.KEY_VERSION) -> list[dict]:
    out = []
    for d, link, clear in entries:
        d = dict(d, key_version=version)
        if link:
            d["url"] = link
            if clear:
                d.update(CLEAN)
        out.append(d)
    return out


def _log_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if REWRITTEN in r.getMessage()]


def _new_posts(lib: Library, root, platform: str, author: str, src: str, n: int) -> None:
    folder = root / platform / author
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        p = folder / f"2026010{i + 1}_{author}{i}_1.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0" + bytes(64))
        assert lib.add_file(p, root=root, new=True, src=src)


def test_the_v012_fixture_has_the_69745f2_shape():
    assert set(V012_KEYS) <= {f.name for f in fields(Subscription)}
    assert len({SUBS.sub_key(d["url"]) for d, _, _ in V012_FILE}) == len(V012_FILE), "one key each"


@pytest.mark.parametrize("library", [True, False], ids=["library", "no library"])
def test_link_migration_on_a_v012_file(og_tmp, caplog, library):
    f = og_tmp / "subscriptions.json"
    f.write_text(json.dumps([d for d, _, _ in V012_FILE], ensure_ascii=False, indent=2), "utf-8")
    lib = Library(og_tmp / "library.db") if library else None
    try:
        if lib is not None:
            root = og_tmp / "dl"
            _new_posts(lib, root, "x", "NASA", "x:profile:nasa", 2)
            _new_posts(lib, root, "bilibili", "某UP", "bilibili:profile:2", 1)
            _new_posts(lib, root, "threads", "zuck", "threads:profile:zuck", 1)
            before = lib.new_counts()
        store = SubscriptionStore.load(f)
        keys = [s.key for s in store.items]
        with caplog.at_level(logging.INFO, logger="cozone"):
            assert SUBS.migrate_legacy_keys(store, lib.rename_src if lib else None) == []
        want = _migrated(V012_FILE)
        assert json.loads(f.read_text("utf-8")) == want
        assert [s.key for s in store.items] == keys, "the identity stays"
        assert [Subscription.from_dict(d).key for d in want] == keys
        if lib is not None:
            assert lib.new_counts() == before and set(before) <= set(keys), "「新」 stays with the subscription"
        assert _log_lines(caplog) == [
            "订阅「NASA 官方」的链接已改为作品页 https://x.com/NASA（原链接 https://x.com/NASA/highlights）",
            "订阅「sciguy」的链接已改为作品页 https://twitter.com/sciguy（原链接 https://twitter.com/sciguy/articles）",
            "订阅「fan」的链接已改为作品页 https://x.com/fan（原链接 https://x.com/fan/superfollows）",
            "订阅「zuck」的链接已改为作品页 https://www.threads.net/@zuck（原链接 https://www.threads.net/@zuck/replies）",
            "订阅「mosseri」的链接已改为作品页 https://www.threads.com/@mosseri（原链接 "
            "https://www.threads.com/@mosseri/reposts）",
            "订阅「scout2015」的链接已改为作品页 https://www.tiktok.com/@scout2015（原链接 "
            "https://www.tiktok.com/@scout2015/live?lang=en）",
            f"订阅「某UP」的链接已改为作品页 {UP2}（原链接 {UP2}/dynamic，「暂不支持」的记录已清除）",
            f"订阅「3」的链接已改为作品页 {UP3}（原链接 {UP3}/upload/opus，「暂不支持」的记录已清除）",
        ]
        # once: the next start changes nothing, writes nothing, logs nothing
        caplog.clear()
        text = f.read_text("utf-8")
        again = SubscriptionStore.load(f)
        with caplog.at_level(logging.INFO, logger="cozone"):
            assert SUBS.migrate_legacy_keys(again, lib.rename_src if lib else None) == []
            assert SUBS.migrate_links(again) == []
        assert f.read_text("utf-8") == text and _log_lines(caplog) == []
    finally:
        if lib is not None:
            lib.close()


V011_LIST = "https://space.bilibili.com/528182630/lists/111?type=season"
V011_LIST_OLD_KEY = "bilibili:collection:528182630"


def _v011_file() -> list[dict]:
    """subscriptions.json as v0.11 saved it: no v0.12 fields, no key_version."""
    keep = V012_KEYS[:V012_KEYS.index("paused")]
    return [{k: v for k, v in d.items() if k in keep} for d in (
        v012("https://x.com/NASA/highlights", "x", "NASA"),
        v012(UP2 + "/dynamic", "bilibili", "2", last_error=BL_DYN_ERR, **FAILED_TAB),
        v012(V011_LIST, "bilibili", "528182630", kind="collection"))]


def test_link_migration_on_a_v011_file_with_and_without_a_library(og_tmp, caplog):
    f = og_tmp / "subscriptions.json"
    f.write_text(json.dumps(_v011_file(), ensure_ascii=False), "utf-8")
    lib = Library(og_tmp / "library.db")
    try:
        _new_posts(lib, og_tmp / "dl", "bilibili", "某UP", V011_LIST_OLD_KEY, 2)
        store = SubscriptionStore.load(f)
        list_key = store.items[2].key
        assert [s.key_version for s in store.items] == [0, 0, 0] and list_key == V011_LIST_OLD_KEY + ":season:111"
        # no library (library.db could not be opened): the links change, the v0.12 key migration waits
        with caplog.at_level(logging.INFO, logger="cozone"):
            assert SUBS.migrate_legacy_keys(store, None) == []
        saved = json.loads(f.read_text("utf-8"))
        assert [d["url"] for d in saved] == ["https://x.com/NASA", UP2, V011_LIST]
        assert [d["key_version"] for d in saved] == [0, 0, 0]
        assert {k: saved[1][k] for k in CLEAN} == CLEAN and saved[0]["last_run"] == T0 + 100
        assert len(_log_lines(caplog)) == 2
        # the next start has the library: the 「新」 of the list move to its new key, everything is version 2
        caplog.clear()
        store = SubscriptionStore.load(f)
        with caplog.at_level(logging.INFO, logger="cozone"):
            assert SUBS.migrate_legacy_keys(store, lib.rename_src) == [(V011_LIST_OLD_KEY, list_key, 2)]
        assert _log_lines(caplog) == [] and lib.new_counts() == {list_key: 2}
        assert [d["key_version"] for d in json.loads(f.read_text("utf-8"))] == [SUBS.KEY_VERSION] * 3
        # a v0.11 file and a library at once: both in one start
        f.write_text(json.dumps(_v011_file(), ensure_ascii=False), "utf-8")
        lib.rename_src(list_key, V011_LIST_OLD_KEY)
        store = SubscriptionStore.load(f)
        assert SUBS.migrate_legacy_keys(store, lib.rename_src) == [(V011_LIST_OLD_KEY, list_key, 2)]
        saved = json.loads(f.read_text("utf-8"))
        assert [(d["url"], d["key_version"]) for d in saved] == [
            ("https://x.com/NASA", 2), (UP2, 2), (V011_LIST, 2)]
    finally:
        lib.close()


def test_the_v012_key_migration_never_runs_again_on_a_v012_file(og_tmp):
    """A B站 list subscription v0.12 migrated already (key_version 1): the v0.13 start only bumps its version; the
    「新」 still under the old key (e.g. of a list link without an id, removed since) is not moved a second time."""
    f = og_tmp / "subscriptions.json"
    f.write_text(json.dumps([v012(V011_LIST, "bilibili", "528182630", kind="collection")], ensure_ascii=False), "utf-8")
    lib = Library(og_tmp / "library.db")
    try:
        _new_posts(lib, og_tmp / "dl", "bilibili", "某UP", V011_LIST_OLD_KEY, 2)
        calls = []

        def rename_src(old, new):
            calls.append((old, new))
            return lib.rename_src(old, new)

        store = SubscriptionStore.load(f)
        assert SUBS.migrate_legacy_keys(store, rename_src) == [] and calls == []
        assert lib.new_counts() == {V011_LIST_OLD_KEY: 2}
        assert [d["key_version"] for d in json.loads(f.read_text("utf-8"))] == [SUBS.KEY_VERSION]
    finally:
        lib.close()


def test_link_migration_of_hand_edited_links(og_tmp):
    """Links as a user may have typed them into the file; the key never changes."""
    cases = [("x.com/NASA/highlights", "https://x.com/NASA"),                  # (no scheme)
             ("https://mobile.twitter.com/NASA/Highlights/", "https://mobile.twitter.com/NASA"),
             ("https://x.com/NASA/highlights/extra?s=20", "https://x.com/NASA"),
             (UP2 + "/dynamic?spm_id_from=333.1007", UP2), (UP2 + "/upload/opus/", UP2),
             ("https://space.bilibili.com/dynamic", None),                      # (no mid: a works page of 「dynamic」)
             ("https://x.com/i/lists/123", None), ("https://www.tiktok.com/@nasa/video/7", None)]
    store = SubscriptionStore(og_tmp / "subs.json")
    for url, _ in cases:
        store.items.append(Subscription(url=url, platform=classify(url).platform.value, ident="", key_version=1))
    keys = [s.key for s in store.items]
    assert SUBS.migrate_links(store) == [(u, n) for u, n in cases if n]
    assert [s.url for s in store.items] == [n or u for u, n in cases] and [s.key for s in store.items] == keys
    assert all(s.key_version == SUBS.KEY_VERSION for s in store.items)


# ====================================================================== C1: in the main window
@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _start(og_tmp, **settings):
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw

    qt_helpers.silence_message_boxes(mw)
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    for k, v in settings.items():
        setattr(s, k, v)
    return mw.MainWindow(s)


def _stop(w) -> None:
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    w = _start(og_tmp)
    w._set_paused(True)
    yield w
    _stop(w)


def test_the_main_window_migrates_the_links_at_start_before_any_update(app, fresh_appdata, og_tmp):
    from cozone.core.settings import subscriptions_file

    entries = [V012_FILE[0], V012_FILE[6], V012_FILE[-3]]
    subscriptions_file().write_text(json.dumps([d for d, _, _ in entries], ensure_ascii=False), "utf-8")
    w = _start(og_tmp)
    try:
        w._set_paused(True)
        want = _migrated(entries)
        assert [s.url for s in w.subs] == [d["url"] for d in want]
        assert json.loads(subscriptions_file().read_text("utf-8")) == want
        x, up = w.subs.items[0], w.subs.items[1]
        assert (x.name, x.images, x.videos, x.max_items, x.interval_hours, x.notify) == (
            "NASA 官方", True, False, 50, 6, False)
        assert (up.last_ok, up.fail_streak, up.outcome) == (True, 0, "never")
        assert w.update_subscriptions(list(w.subs.items)) == (3, 0)
        assert sorted(t.spec.url for t in w.sched.tasks.values()) == sorted(d["url"] for d in want)
    finally:
        _stop(w)


def test_window_and_right_click_treat_the_opus_page_as_the_up(win):
    from PySide6.QtWidgets import QApplication

    w = win
    dlg = w._open_subscriptions()
    try:
        dlg.add_box.setPlainText(UP2 + "/upload/opus")
        dlg._add_from_box()
        assert "新增 1 个订阅" in dlg.status.text() and [s.url for s in w.subs] == [UP2]
        dlg.add_box.setPlainText(UP2)
        dlg._add_from_box()
        assert dlg.status.text() == "1 个已在列表中" and len(w.subs) == 1
        dlg.add_box.setPlainText(UP3)
        dlg._add_from_box()
        dlg.add_box.setPlainText(f"{UP3}/upload/opus\n{UP3}/dynamic\nhttps://m.bilibili.com/space/3")
        dlg._add_from_box()
        assert dlg.status.text() == "3 个已在列表中" and [s.url for s in w.subs] == [UP2, UP3]
    finally:
        dlg.close()
        QApplication.processEvents()
    # 右键「加入订阅」 on a one-off task of the 图文 / 动态 page: already subscribed (the UP主)
    assert w._subscribed(UP2 + "/upload/opus") and w._subscribed(UP3 + "/dynamic")
    # an update downloads the works page, as the subscription's 图片 / 视频 choice says
    assert w.update_subscriptions(list(w.subs.items)) == (2, 0)
    assert sorted(t.spec.url for t in w.sched.tasks.values()) == [UP2, UP3]


def test_the_input_preview_marks_a_pasted_link_of_a_refused_list(win):
    w = win
    w.input.setPlainText("https://x.com/nasa/likes\nhttps://x.com/nasa/highlights\nhttps://live.bilibili.com/123\n"
                         "https://www.douyin.com/user/self\nhttps://space.bilibili.com/2/upload/opus\n"
                         "https://m.bilibili.com/space/2")
    w._preview_links()
    # (v0.17: two links or more are counted first; each link's label is in the tooltip)
    assert w._preview_full == "识别到 6 个链接（⚠ 4 个不支持 · 1 个同账号其他页需稍后加入）：哔哩哔哩 主页 2"
    labels = [ln.split("  ")[0] for ln in w.preview.toolTip().split("\n\n", 1)[1].splitlines()]
    assert labels == ["X / Twitter·主页（喜欢，不支持）", "X / Twitter·主页（精选，不支持）",
                      "哔哩哔哩·直播（不支持）", "抖音·主页（我的主页，不支持）", "哔哩哔哩·主页",
                      "哔哩哔哩·主页（本次已有同账号的另一页面，先完成前一项再加本页）"]
    rows = w._input_controller_obj().analysis.rows
    assert [row.decision for row in rows] == ['refused'] * 4 + ['ready', 'queued_other_page']
    assert rows[4].candidate.runtime_key == rows[5].candidate.runtime_key
    assert rows[4].candidate.editor_key != rows[5].candidate.editor_key
    w.input.setPlainText("https://www.xiaohongshu.com/board/5f0000000000000000000002")
    w._preview_links()
    assert w._preview_full == "识别到：小红书·专辑（不支持）", "(final review: what it is, not 「未知」)"
    w.input.setPlainText("https://x.com/nasa")
    w._preview_links()
    assert w._preview_full == "识别到：X / Twitter·主页"


# ====================================================================== C2 / C4: helpers
T_FIX = 1_790_000_000.0
UP_DIR = ("bilibili", "UP主A")
OLD_V = "20260101_BV1aa411c7aa_旧视频.mp4"
NEW_V = "20260301_BV1bb411c7bb_新视频.mp4"
BAD_V = "20260201_BV1cc411c7cc_坏视频.mp4"
OPUS = "1000000000000000001"
OPUS_A, OPUS_B, OPUS_C = (f"20260302_{OPUS}_{i}.jpg" for i in (1, 2, 3))
CUT_MARKER = f"2026-01-01 10:00 {common.CUT_SHORT_REASON}\n"
_HMS = re.compile(r"\d{2}:\d{2}:\d{2}")


def _evs(buf: io.StringIO) -> list[dict]:
    return [parse_line(line) for line in buf.getvalue().splitlines()]


def _files(evs: list[dict]) -> list[dict]:
    return [e for e in evs if e["t"] == "file"]


@pytest.fixture
def fixed_clock(monkeypatch):
    """The markers' clock (their first line carries the date): byte-identical texts across runs."""
    monkeypatch.setattr(common, "clock", lambda: T_FIX)


@pytest.fixture(scope="module")
def _img_server():
    """A loopback image host: /ok/<name> answers with a small JPEG, everything else is 404."""
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b"\xff\xd8\xff\xe0" + bytes(512) if self.path.startswith("/ok/") else b""
            self.send_response(200 if body else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def host(_img_server, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")         # never through a system proxy
    monkeypatch.setattr(base, "_retry_sleep", lambda attempt, retry_after=None: None)
    return _img_server


def _worker(monkeypatch, root: Path, body, url: str = UP2, **opts) -> list[dict]:
    """The real worker (routing, IGNORE_DELETED, its ending: settle_listings, the local cut, ``done``) around a fake
    engine ``body(spec, em)``: the events it wrote."""
    import cozone.engines as engines

    class Engine:
        def run(self, spec, em):
            body(spec, em)

    monkeypatch.setattr(engines, "get_engine", lambda platform: Engine())
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    r = classify(url)
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url=url, platform=r.platform.value, kind=r.kind.value, out_dir=str(root),
                               options=TaskOptions(**opts)), Emitter(buf))
    return _evs(buf)


def _up_root(og_tmp, name: str, marker: str | None = None) -> Path:
    """A download root whose UP主 folder holds a video downloaded before (and ``marker`` as its .og_incomplete)."""
    root = og_tmp / name
    folder = root.joinpath(*UP_DIR)
    folder.mkdir(parents=True)
    (folder / OLD_V).write_bytes(b"\x00" * 64)
    if marker is not None:
        (folder / common.INCOMPLETE_FILE).write_text(marker, "utf-8")
    return root


def _videos(spec, em, *, new: bool = True, bad: bool = False, settle: bool = True) -> Path:
    """The works part of a B站 profile run as G1 ends it: listed to its end, every download reported, then (with
    ``settle``) ``em.settled``."""
    folder = Path(spec.out_dir).joinpath(*UP_DIR)
    common.plan_scan(spec, em, folder)
    em.add_total(1)
    em.file("skip", str(folder / OLD_V), "已下载过")
    if new:
        (folder / NEW_V).write_bytes(b"\x00" * 64)
        em.add_total(1)
        em.file("ok", str(folder / NEW_V))
    if bad:
        em.add_total(1)
        em.file("fail", str(folder / BAD_V), "HTTPError: 404 Client Error: Not Found")
    common.finish_listing(em, folder, complete=True)
    if settle:
        assert em.settled(folder)
    return folder


def _opus(spec, em, host: str, folder: Path, *, bad: bool = False, plain: bool = False) -> None:
    """The 图文 phase after it: a real MediaDownloader on ``em.side()`` (``plain``: on ``em``, as without C2)."""
    dl = base.MediaDownloader(spec, em if plain else em.side())
    dl.add(f"{host}/ok/{OPUS_A}", folder / OPUS_A)
    if bad:
        dl.add(f"{host}/gone/{OPUS_B}", folder / OPUS_B)
    dl.wait()


def _profile_run(monkeypatch, root: Path, host: str, opus=None, **videos) -> tuple[list[dict], bytes | None]:
    """One B站 profile task through the real worker: ``_videos``, then the 图文 phase (``opus``: None = none, else the
    keywords of ``_opus``) -> (its events, the UP主 folder's .og_incomplete bytes or None)."""
    def body(spec, em):
        folder = _videos(spec, em, **videos)
        if opus is not None:
            _opus(spec, em, host, folder, **opus)

    evs = _worker(monkeypatch, root, body)
    m = root.joinpath(*UP_DIR, common.INCOMPLETE_FILE)
    return evs, (m.read_bytes() if m.exists() else None)


class _Proc:
    """A worker process that has exited already (nothing to kill)."""

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def live(monkeypatch, fresh_appdata):
    """Schedulers without their loop thread; ``sched.run(st, script)`` drives the real ``_run`` / ``_finish`` over the
    worker's events, and a callable in the script is an interruption from another thread right then (取消 / 暂停 /
    the watchdog / exit): the worker is gone after it, its stream ends.  ``sched.indexed``: what ``on_file`` got."""
    monkeypatch.setattr(SM.Scheduler, "_loop", lambda self: None)
    monkeypatch.setattr(SM, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(SM, "feed_spec", lambda proc, spec: None)
    box: dict = {}

    def iter_events(proc):
        for item in box["script"]:
            if callable(item):
                item()
                return
            yield item

    monkeypatch.setattr(SM, "iter_events", iter_events)
    made: list = []

    def make(retries: int = 0):
        sched = SM.Scheduler(lambda: (1, {}), lambda st: None, auto_retry=lambda: retries)
        sched.clock = lambda: T_FIX
        sched.indexed = []
        sched.on_file = lambda st, status, path: sched.indexed.append((status, path))

        def run(st, script):
            box["script"] = list(script)
            st.status = SM.RUNNING
            sched._run(st)

        sched.run = run
        made.append(sched)
        return sched

    yield make
    for s in made:
        s.shutdown()


def _profile_task(sched, root: Path, url: str = UP2, platform: str = "bilibili", **opts) -> TaskState:
    return sched.add(TaskSpec(url=url, platform=platform, kind="profile", out_dir=str(root),
                              options=TaskOptions(**opts)))


# ====================================================================== C2: side files
def test_side_files_count_but_never_join_the_listings(og_tmp):
    folder, other = og_tmp / "up", og_tmp / "elsewhere"
    buf = io.StringIO()
    em = Emitter(buf)
    side = em.side()
    assert isinstance(side, SideEmitter) and side.side() is side
    em.file("ok", str(folder / NEW_V))
    for status, name, msg in (("ok", OPUS_A, ""), ("skip", OPUS_B, "已存在"), ("fail", OPUS_C, "HTTPError: 404")):
        side.file(status, str(folder / name), msg)
    side.file("ok", str(other / OPUS_A), listing=True)          # (the side emitter's files are side files, always)
    em.file("fail", str(other / NEW_V), "HTTPError: 404", listing=False)
    side.file("fail", "1000000000000000002", "跳过异常作品：KeyError: 'pics'")   # a whole post (common.guard)
    assert (em.ok, em.skip, em.fail) == (3, 1, 3)
    assert list(em.folders) == list(em.saved_folders) == [str(folder)] and em.failed == []
    assert em.local_folders == {} and em.local_fail == 0 and em.local_error is None
    files = _files(_evs(buf))
    assert files[0] == {"t": "file", "status": "ok", "path": str(folder / NEW_V), "msg": ""}, "the old shape"
    assert all(e["listing"] is False for e in files[1:]) and len(files) == 7
    # a local failure of a side file counts and stops the task as before; still no folder of a listing
    side.file("fail", str(other / OPUS_B), "OSError: [Errno 28] No space left on device")
    side.file("ok", str(folder / OPUS_C), "dry-run", dry_run=True)
    last, planned = _files(_evs(buf))[-2:]
    assert (last["local"], last["listing"]) == (True, False) and em.local_fail == 1
    assert isinstance(em.local_error, LocalError) and em.local_folders == {} and em.failed == []
    assert planned == {"t": "file", "status": "ok", "path": str(folder / OPUS_C), "msg": "dry-run", "dry_run": True,
                       "listing": False}
    assert list(em.saved_folders) == [str(folder)]


def test_a_media_downloader_on_em_side_reports_side_files_without_knowing(monkeypatch, og_tmp, host):
    folder = og_tmp.joinpath("dl", *UP_DIR)
    folder.mkdir(parents=True)
    (folder / OPUS_C).write_bytes(b"\xff\xd8" + bytes(32))                       # there already
    live_mp4 = f"20260302_{OPUS}_4_live.mp4"
    buf = io.StringIO()
    em = Emitter(buf)
    side = em.side()
    spec = TaskSpec(url=UP2, platform="bilibili", kind="profile", out_dir=str(og_tmp / "dl"),
                    options=TaskOptions(max_file_mb=1))
    dl = base.MediaDownloader(spec, side)
    dl.add(f"{host}/ok/a.jpg", folder / OPUS_A)                                   # saved
    dl.add(f"{host}/gone/b.jpg", folder / OPUS_B)                                 # 404
    dl.add(f"{host}/ok/c.jpg", folder / OPUS_C)                                   # skipped: there
    dl.add(f"{host}/ok/d.mp4", folder / live_mp4, size=5 * base.MB)               # skipped: over 最大文件
    dl.wait()
    files = _files(_evs(buf))
    assert sorted((Path(e["path"]).name, e["status"]) for e in files) == sorted(
        [(OPUS_A, "ok"), (OPUS_B, "fail"), (OPUS_C, "skip"), (live_mp4, "skip")])
    assert all(e["listing"] is False for e in files) and (folder / OPUS_A).is_file()
    assert (em.ok, em.skip, em.fail, em._total) == (1, 2, 1, 4)
    assert em.failed == [] and em.folders == em.saved_folders == em.local_folders == {} and em.local_error is None
    # a dry run plans them the same way
    dry = base.MediaDownloader(replace(spec, options=TaskOptions(dry_run=True)), side)
    dry.add(f"{host}/ok/e.jpg", folder / f"20260302_{OPUS}_5.jpg")
    dry.wait()
    assert _files(_evs(buf))[-1] == {"t": "file", "status": "ok", "path": str(folder / f"20260302_{OPUS}_5.jpg"),
                                     "msg": "dry-run", "dry_run": True, "listing": False}
    # once-per-task notes and attributes are the emitter's own (read, written and deleted through the side emitter)
    base.note_quality(side, 720, 720, 1080)
    base.note_quality(em, 720, 720, 1080)
    assert [e["msg"] for e in _evs(buf) if e["t"] == "log"].count("画质上限 720p：选择 720p（原画 1080p）") == 1
    side._og_probe = 1
    assert em._og_probe == 1
    del side._og_probe
    assert not hasattr(em, "_og_probe")
    side.mark_incomplete("图文列表未完整")
    assert em.incomplete and em.incomplete_reason == "图文列表未完整"

    # a full disk on a side file stops the task: the emitter's local_error, every downloader of the task refuses
    def full(self, url, path, headers=None, size=None):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(base.MediaDownloader, "fetch", full)
    stop = base.MediaDownloader(spec, side)
    stop.add(f"{host}/ok/f.jpg", folder / f"20260302_{OPUS}_6.jpg")
    with pytest.raises(DiskFullError):
        stop.wait()
    assert isinstance(em.local_error, DiskFullError) and em.local_fail == 1 and em.local_folders == {}
    last = _files(_evs(buf))[-1]
    assert (last["status"], last["local"], last["listing"]) == ("fail", True, False)
    assert any(e["t"] == "log" and e["level"] == "warn" and "本任务停止下载" in e["msg"] for e in _evs(buf))
    with pytest.raises(LocalError):
        base.MediaDownloader(spec, em).add(f"{host}/ok/g.jpg", folder / NEW_V)


@pytest.mark.parametrize("marker", [None, CUT_MARKER], ids=["no marker", "cut-short marker"])
@pytest.mark.parametrize("bad", [False, True], ids=["videos fine", "a video failed"])
@pytest.mark.parametrize("new", [True, False], ids=["new videos", "nothing new"])
def test_a_failing_side_file_leaves_the_listing_marker_byte_identical(monkeypatch, og_tmp, host, fixed_clock, new,
                                                                       bad, marker):
    """plan013_critic/p1_opus_fail_marker.py through the real worker: the 图文 phase after the settled videos (none /
    one saved / one saved and one 404) never changes the video listing's .og_incomplete nor ``done.incomplete``."""
    runs = {}
    for name, opus in (("no opus", None), ("opus ok", {}), ("opus 404", {"bad": True})):
        evs, got = _profile_run(monkeypatch, _up_root(og_tmp, name, marker), host, opus=opus, new=new, bad=bad)
        assert [e for e in evs if e["t"] == "error"] == [] and evs[-1]["t"] == "done"
        runs[name] = (got, evs[-1]["incomplete"])
        if name == "opus 404":
            assert {k: evs[-1][k] for k in ("ok", "skip", "fail")} == {"ok": new + 1, "skip": 1, "fail": bad + 1}
    assert runs["no opus"] == runs["opus ok"] == runs["opus 404"], runs
    got, incomplete = runs["opus 404"]
    assert incomplete is False
    if bad:                     # the listing's own failure settles as before: only the video is on record
        text = got.decode("utf-8")
        assert "kind: failed" in text and f"failed: {BAD_V}" in text and OPUS not in text
    else:
        assert got is None, "a complete listing clears its marker, whatever the 图文 phase did"
    # without C2 (the 图文 files on the emitter itself) the same 404 is a failure of the video listing
    _, plain = _profile_run(monkeypatch, _up_root(og_tmp, "plain", marker), host, opus={"bad": True, "plain": True},
                            new=new, bad=bad, settle=False)
    assert plain is not None and f"failed: {OPUS_B}".encode() in plain


@pytest.mark.parametrize("settle", [True, False], ids=["after settled", "before settled"])
def test_a_local_failure_of_a_side_file_still_stops_the_task(monkeypatch, og_tmp, host, fixed_clock, live, settle):
    def full(self, url, path, headers=None, size=None):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(base.MediaDownloader, "fetch", full)
    root = _up_root(og_tmp, "dl")
    evs, marker = _profile_run(monkeypatch, root, host, opus={}, new=True, settle=settle)
    side = [e for e in _files(evs) if e.get("listing") is False]
    assert [(e["status"], e["local"]) for e in side] == [("fail", True)]
    err = [e for e in evs if e["t"] == "error"]
    assert len(err) == 1 and (err[0]["kind"], err[0]["local"]) == ("local", "disk")
    if settle:
        assert marker is None and evs[-1]["incomplete"] is False, "the settled listing has no gap to record"
    else:                       # as before: the folder the task saved a new video in is marked
        assert common.LOCAL_CUT_REASON in marker.decode("utf-8") and evs[-1]["incomplete"] is True
    # the scheduler: the task waits at the disk gate (no retry used, no failure)
    monkeypatch.setattr(SM, "free_space", lambda p: (100 * SM._MB, 1000 * SM.GB))
    sched = live()
    st = _profile_task(sched, root)
    sched.run(st, evs)
    assert (st.status, st.local_wait, st.error_kind, st.retries) == (SM.QUEUED, "disk", "local", 0)


def test_the_scheduler_reads_side_files_and_settled(monkeypatch, og_tmp, host, fixed_clock, live):
    root = _up_root(og_tmp, "dl")
    evs, _ = _profile_run(monkeypatch, root, host, opus={"bad": True}, new=True)
    up = str(root.joinpath(*UP_DIR))
    assert [e for e in evs if e["t"] == "settled"] == [{"t": "settled", "folder": up, "n": 1}]
    sched = live()
    st = _profile_task(sched, root)
    sched.run(st, evs)
    assert (st.status, st.ok, st.skip, st.fail, st.side_ok, st.settled_ok) == (SM.DONE, 2, 1, 1, 1, 1)
    assert st.message == "完成：新下载 2，已存在 1，失败 1" and st.folder == up
    assert st.saved_folders == {} and not st.cut_short and not st.interrupted and not st.incomplete
    assert sorted(sched.indexed) == sorted([("skip", str(Path(up) / OLD_V)), ("ok", str(Path(up) / NEW_V)),
                                            ("ok", str(Path(up) / OPUS_A))]), "side files are indexed as before"
    # the same stream without ``settled``: the folder stays what an interruption would mark
    st2_sched = live()
    st2 = _profile_task(st2_sched, root)
    st2_sched.run(st2, [e for e in evs if e["t"] != "settled"])
    assert (st2.ok, st2.side_ok, st2.settled_ok, list(st2.saved_folders)) == (2, 1, 0, [up]) and st2.cut_short
    # the folder however the event spells it; junk counts as nothing
    st3_sched = live()
    st3 = _profile_task(st3_sched, root)
    st3_sched.run(st3, [{"t": "file", "status": "ok", "path": str(Path(up) / NEW_V), "msg": ""},
                        {"t": "settled", "folder": "\\\\?\\" + up.upper() + "\\", "n": "x"},
                        {"t": "settled", "n": 5}])
    assert st3.saved_folders == {} and st3.settled_ok == 0 and st3.cut_short


def _stream(a: Path, b: Path, variant: str) -> list[dict]:
    """What a worker wrote before it was killed: a new video in ``a`` and 图文 files next to it, ``before`` or
    ``after`` ``a`` settled; ``mixed``: after it, and a new file of another listing (``b``)."""
    buf = io.StringIO()
    em = Emitter(buf)
    em.add_total(1)
    em.file("ok", str(a / NEW_V))
    if variant != "before":
        assert em.settled(a)
    if variant == "mixed":
        em.add_total(1)
        em.file("ok", str(b / NEW_V))
    side = em.side()
    side.add_total(2)
    side.file("ok", str(a / OPUS_A))
    side.file("fail", str(a / OPUS_B), "HTTPError: 404 Client Error")
    return _evs(buf)


def _interruption(sched, st, how: str):
    def go():
        if how == "cancel":
            sched.cancel(st.id)
        elif how == "pause":
            assert sched.pause(st.id)
        elif how == "watchdog":
            st.last_event_at = time.monotonic() - SM.WATCHDOG_SECS - 5
            sched._last_watch = 0.0
            assert sched._watchdog() == [st]
        else:
            sched.shutdown()
    return go


@pytest.mark.parametrize("variant", ["before", "after", "mixed"])
@pytest.mark.parametrize("how", ["cancel", "pause", "watchdog", "quit"])
def test_an_interruption_after_settled_never_marks_the_settled_folder(live, og_tmp, how, variant):
    a, b = og_tmp / "dl" / "bilibili" / "UP主A", og_tmp / "dl" / "bilibili" / "合集_B"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    sched = live()
    st = _profile_task(sched, og_tmp / "dl", stop_on_existing=5)
    sched.run(st, _stream(a, b, variant) + [_interruption(sched, st, how)])
    assert st.status == {"cancel": SM.CANCELED, "pause": SM.PAUSED, "watchdog": SM.FAILED, "quit": SM.QUEUED}[how]
    marked = [f for f in (a, b) if common.IncompleteMarker(f).exists()]
    assert marked == {"before": [a], "after": [], "mixed": [b]}[variant]
    assert all(common.CUT_SHORT_REASON in common.IncompleteMarker(f).text() for f in marked)
    said = "作者文件夹已记下「未完整」：之后重试或订阅更新都会完整扫描一次补齐" in [m for _, _, m in st.logs]
    assert said == bool(marked)
    if how == "quit":           # re-queued with fresh counters; one full scan only when there is a gap (as below)
        assert (st.ok, st.side_ok, st.settled_ok) == (0, 0, 0) and st.interrupted == (variant != "after")
        return
    assert (st.ok, st.side_ok, st.settled_ok) == {"before": (2, 1, 0), "after": (2, 1, 1), "mixed": (3, 1, 1)}[variant]
    if how == "watchdog":       # a hang is retried with a full scan whatever it saved (_finish unchanged)
        assert st.interrupted
    else:                       # 重试 / 继续 scan everything once only when there is a gap
        assert st.interrupted == (variant != "after")


@pytest.mark.parametrize("variant,was,full", [("after", False, False), ("after", True, True), ("before", False, True),
                                              ("mixed", False, True), ("nothing", False, True)])
def test_an_exit_after_every_new_file_settled_restarts_without_a_full_scan(live, og_tmp, variant, was, full):
    """退出 during the 图文 phase (G1): the re-queued task keeps the flag it had, so the next start does not scan the
    settled listing again; a new file of a listing that did not settle - or an attempt that saved nothing - is marked
    as before.  ``was``: the attempt was the full scan an earlier cut-short run asked for."""
    a, b = og_tmp / "dl" / "bilibili" / "UP主A", og_tmp / "dl" / "bilibili" / "合集_B"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    sched = live()
    st = _profile_task(sched, og_tmp / "dl", stop_on_existing=5)
    st.interrupted = was
    stream = ([{"t": "file", "status": "skip", "path": str(a / OLD_V), "msg": "已存在"}] if variant == "nothing"
              else _stream(a, b, variant))
    sched.run(st, stream + [_interruption(sched, st, "quit")])
    assert (st.status, st.message, st.interrupted) == (SM.QUEUED, SM.INTERRUPTED_NOTE, full)
    assert TaskState.from_dict(sched.snapshot()[0]).interrupted == full, "what the next start takes over"
    assert common.IncompleteMarker(a).exists() == (variant == "before")


def test_side_and_settled_counters_persist_like_ok_and_reset_with_it(live, og_tmp):
    st = TaskState(TaskSpec(url=UP2, platform="bilibili", kind="profile", out_dir=str(og_tmp)))
    keys = set(st.to_dict())
    assert keys == {"spec", "status", "total", "ok", "skip", "fail", "message", "folder", "started", "ended",
                    "bytes_done", "retries", "auto_updated", "incomplete", "error_kind", "priority", "order",
                    "interrupted", "not_before"}, "a task without the new signals saves what 69745f2 saved"
    st.ok, st.side_ok, st.settled_ok = 5, 2, 3
    assert not st.cut_short
    st.ok = 6
    assert st.cut_short
    d = st.to_dict()
    assert (d["side_ok"], d["settled_ok"]) == (2, 3) and set(d) == keys | {"side_ok", "settled_ok"}
    back = TaskState.from_dict(dict(d, status=SM.PAUSED))
    assert (back.ok, back.side_ok, back.settled_ok, back.cut_short) == (6, 2, 3, True)
    old = TaskState.from_dict({k: v for k, v in d.items() if k not in ("side_ok", "settled_ok")})
    assert (old.side_ok, old.settled_ok) == (0, 0), "an older tasks.json"
    junk = TaskState.from_dict(dict(d, side_ok="x", settled_ok=-4))
    assert (junk.side_ok, junk.settled_ok) == (0, 0)
    running = TaskState.from_dict(dict(d, status=SM.RUNNING))      # cut by the last exit
    assert (running.ok, running.side_ok, running.settled_ok, running.interrupted) == (0, 0, 0, True)
    back.mark_interrupted(reset_counters=False)
    assert (back.side_ok, back.settled_ok) == (2, 3)
    back.mark_interrupted()
    assert (back.ok, back.side_ok, back.settled_ok) == (0, 0, 0)
    sched = live()
    t = _profile_task(sched, og_tmp)
    t.ok, t.side_ok, t.settled_ok = 4, 1, 2
    sched._requeue(t, keep_logs=True)
    assert (t.ok, t.side_ok, t.settled_ok, t.ok_before) == (0, 0, 0, 4)


def test_settled_takes_the_folder_out_of_what_an_interruption_marks(og_tmp):
    a, b = og_tmp / "A", og_tmp / "B"
    buf = io.StringIO()
    em = Emitter(buf)
    for path, status, msg in ((a / "1.jpg", "ok", ""), (a / "2.jpg", "ok", ""), (b / "1.jpg", "ok", ""),
                              (a / "3.jpg", "fail", "HTTPError: 404"),
                              (a / "4.jpg", "fail", "OSError: [Errno 28] No space left on device")):
        em.add_total(1)
        em.file(status, str(path), msg)
    assert list(em.saved_folders) == list(em.folders) == [str(a), str(b)]
    # the folder however it is written (extended-length prefix, case, a trailing separator)
    spelled = "\\\\?\\" + str(a).upper() + "\\"
    assert folder_key(spelled) == folder_key(a) != folder_key(b)
    assert em.settled(spelled)
    assert list(em.saved_folders) == list(em.folders) == [str(b)]
    assert em.failed == [str(a / "3.jpg")] and list(em.local_folders) == [str(a)], "failures stay on record"
    assert em.settled(a)                                  # again: nothing new since
    em.add_total(1)
    em.file("ok", str(a / "5.jpg"))
    assert list(em.saved_folders) == [str(b), str(a)], "a new file of the listing opens it again"
    assert em.settled(a)
    # while files of the task are still downloading nothing settles
    em.add_total(2)
    em.file("ok", str(b / "2.jpg"))
    assert not em.settled(b) and list(em.saved_folders) == [str(b)]
    em.file("ok", str(b / "3.jpg"))
    assert em.settled(b) and em.saved_folders == em.folders == {}
    assert not em.settled("")
    evs = _evs(buf)
    assert [e for e in evs if e["t"] == "settled"] == [
        {"t": "settled", "folder": str(a).upper() + "\\", "n": 2}, {"t": "settled", "folder": str(a), "n": 0},
        {"t": "settled", "folder": str(a), "n": 1}, {"t": "settled", "folder": str(b), "n": 3}]
    assert [e["msg"] for e in evs if e["t"] == "log"] == [f"列表未结清：还有 1 个文件在下载（{b}）"]
    assert [e["level"] for e in evs if e["t"] == "log"] == ["debug"]


# ====================================================================== C2: rate_cut
def test_rate_cut_is_the_rate_limited_event_with_a_cut_flag():
    buf = io.StringIO()
    em = Emitter(buf)
    em.rate_cut("@nasa被限流截断")
    em.side().rate_cut()
    assert _evs(buf) == [{"t": "rate_limited", "wait": 120.0, "msg": "@nasa被限流截断", "cut": True},
                         {"t": "rate_limited", "wait": 120.0, "msg": "", "cut": True}]
    assert RATE_CUT_WAIT == SM.retry_delay(1, rate_limited=True) == 120.0, "the cooldown of a first rate limit"
    assert (em.ok, em.incomplete) == (0, False), "the event alone changes nothing on the emitter"
    params = inspect.signature(SM.Scheduler._rate_limit_wait).parameters
    assert list(params) == ["self", "st", "wait", "msg", "cut"]
    assert (params["msg"].default, params["cut"].default) == ("", False)


def test_a_cut_cools_the_platform_down_exactly_like_a_plain_rate_limited_event(live, og_tmp):
    seen = {}
    out = og_tmp / "dl"
    for flavour in ("plain", "cut"):
        sched = live()
        calls: list = []
        real = sched._rate_limit_wait

        def spy(st, wait, msg="", cut=False, real=real, calls=calls):
            calls.append(cut)
            real(st, wait, msg, cut=cut)

        sched._rate_limit_wait = spy
        ev = {"t": "rate_limited", "wait": RATE_CUT_WAIT, "msg": "某人 的微博列表被限流截断"}
        if flavour == "cut":
            ev["cut"] = True
        st = _profile_task(sched, out, "https://weibo.com/u/2", "weibo")
        sched.run(st, [ev, {"t": "file", "status": "ok", "path": str(out / "weibo" / "某人" / "a.jpg"), "msg": ""},
                       {"t": "done", "ok": 1, "skip": 0, "fail": 0, "incomplete": True}])
        # the watchdog's grace covers the cooldown: a silent worker of the platform is left alone meanwhile
        quiet = _profile_task(sched, out, "https://weibo.com/u/3", "weibo")
        quiet.status, quiet.proc, quiet.last_event_at = SM.RUNNING, _Proc(), time.monotonic() - SM.WATCHDOG_SECS - 5
        sched._last_watch = 0.0
        seen[flavour] = (calls, dict(sched.cooldown_until), dict(sched.throttle), st.status, st.message,
                         [(lvl, _HMS.sub("…", m)) for _, lvl, m in st.logs], sched._watchdog(),
                         sched.cooldown_text("weibo"))
    plain, cut = seen["plain"], seen["cut"]
    assert (plain[0], cut[0]) == ([False], [True]), "the flag reaches _rate_limit_wait"
    # v0.13 G4: the same cooldown, throttle, status, final message, watchdog grace and cooldown text; only the cut's
    # log line is worded for a cut listing
    assert plain[1:5] == cut[1:5] and plain[6:] == cut[6:]
    assert [m for m in plain[5] if "下载进程等待" not in m[1]] == [m for m in cut[5] if "列表被截断" not in m[1]]
    assert ("warn", "平台限流：列表被截断，2 分钟内不再启动 微博 的新任务") in cut[5]
    assert cut[1:4] == ({"weibo": T_FIX + 120.0}, {"weibo": 1}, SM.DONE) and cut[4].startswith(SM.INCOMPLETE_PREFIX)
    assert cut[6] == [] and cut[7] == "平台限流，等待 120 秒"


class _Double:
    """An emitter double as the engines' tests have them: no rate_cut (nor counters or registries of its own)."""

    def __init__(self):
        self.lines: list = []

    def log(self, msg, level="info"):
        self.lines.append((level, msg))

    def warn(self, msg):
        self.log(msg, "warn")

    def mark_incomplete(self, reason=""):
        self.lines.append(("incomplete", reason))


def _interrupted(folder: Path, err: Exception, n_posts: int, em=None):
    """common.listing_interrupted on a real Emitter (or ``em``) -> (the rate_limited events, what it raised)."""
    buf = io.StringIO()
    raised = None
    try:
        common.listing_interrupted(Emitter(buf) if em is None else em, folder, err, n_posts, "@nasa")
    except Exception as e:  # noqa: BLE001
        raised = e
    return [e for e in _evs(buf) if e["t"] == "rate_limited"], raised


def test_listing_interrupted_cools_the_platform_for_a_rate_limit_with_works_only(og_tmp, fixed_clock):
    folder = og_tmp / "instagram" / "nasa"
    folder.mkdir(parents=True)
    cut = [{"t": "rate_limited", "wait": 120.0, "msg": "@nasa被限流截断", "cut": True}]
    assert _interrupted(folder, RateLimitedError("Instagram 限流（HTTP 429）"), 5) == (cut, None)
    assert _interrupted(folder, RuntimeError("HTTP Error 429: Too Many Requests"), 5) == (cut, None), "by its text"
    # nothing listed yet: raised as before (the scheduler cools the platform down for the failed attempt)
    evs, raised = _interrupted(folder, RateLimitedError("HTTP 429"), 0)
    assert evs == [] and isinstance(raised, RateLimitedError)
    # other interruptions keep the files and mark the listing as before, without the event
    for err in (TransientError("第 3 页获取失败: HTTPError 502"), NeedLoginError("需要登录")):
        assert _interrupted(folder, err, 5) == ([], None)
    # this machine's problem, also behind a rate-limit error: a LocalError as before, no event
    evs, raised = _interrupted(folder, RateLimitedError("ConnectionError: getaddrinfo failed"), 5)
    assert evs == [] and isinstance(raised, LocalError)


def test_listing_interrupted_works_with_a_double_without_rate_cut(og_tmp, fixed_clock):
    real, double = og_tmp / "a", og_tmp / "b"
    real.mkdir()
    double.mkdir()
    err = RateLimitedError("Threads 限流（HTTP 429）")
    assert _interrupted(real, err, 3)[1] is None
    em = _Double()
    assert _interrupted(double, err, 3, em) == ([], None)
    assert em.lines[0][0] == "warn" and "已下载的 3 个作品保留" in em.lines[0][1]
    assert ("incomplete", "rate_limited: Threads 限流（HTTP 429）") in em.lines
    text = (real / common.INCOMPLETE_FILE).read_bytes()
    assert text == (double / common.INCOMPLETE_FILE).read_bytes() and b"rate_limited: " in text


@pytest.mark.parametrize("cause", ["rate limit", "page error"])
def test_a_listing_cut_by_a_rate_limit_cools_its_platform_at_once(monkeypatch, og_tmp, fixed_clock, live, cause):
    """plan013_unattended/absorbed_cut.py against the event: a 微博 profile run the rate limit cut after 3 saved works
    ends DONE 不完整 (no error event) and its platform cools down now, so the batch's next 微博 task waits; a cut of
    another kind cools nothing, as before."""
    url, root = "https://weibo.com/u/2803301701", og_tmp / "dl"
    err = (RateLimitedError("微博接口限流（HTTP 418）") if cause == "rate limit"
           else TransientError("第 4 页获取失败：HTTP 502"))

    def body(spec, em):
        folder = Path(spec.out_dir) / "weibo" / "某人"
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            p = folder / f"2026030{i + 1}_P{i}xyz_1.jpg"
            p.write_bytes(b"\xff\xd8" + bytes(32))
            em.add_total(1)
            em.file("ok", str(p))
        common.listing_interrupted(em, folder, err, 3, "某人 的微博列表")

    evs = _worker(monkeypatch, root, body, url)
    cools = cause == "rate limit"
    assert [e for e in evs if e["t"] == "rate_limited"] == (
        [{"t": "rate_limited", "wait": 120.0, "msg": "某人 的微博列表被限流截断", "cut": True}] if cools else [])
    assert [e for e in evs if e["t"] == "error"] == [] and evs[-1]["incomplete"] is True
    sched = live()
    st = _profile_task(sched, root, url, "weibo")
    sched.run(st, evs)
    assert (st.status, st.incomplete, st.ok, st.error_kind) == (SM.DONE, True, 3, "")
    if cools:
        assert sched.cooldown_until == {"weibo": T_FIX + 120.0} and sched.throttle == {"weibo": 1}
        assert sched.cooldown_text("weibo") == "平台限流，等待 120 秒"
    else:
        assert sched.cooldown_until == {} and sched.throttle == {} and sched.cooldown_text("weibo") == ""


# ====================================================================== C4: deleted originals
QUOTED, OWN = "1800000000000000001", "1900000000000000001"
Q_JPG, Q_MP4, Q_TXT = f"20260201_{QUOTED}_1.jpg", f"20260201_{QUOTED}_2.mp4", f"20260201_{QUOTED}.txt"
OWN_JPG = f"20260301_{OWN}_1.jpg"


def test_secondary_deleted_honours_the_record_whatever_ignore_deleted_says(og_tmp):
    from cozone.core import trash

    quoted, other = og_tmp / "x" / "artist", og_tmp / "x" / "fan"
    quoted.mkdir(parents=True)
    other.mkdir()
    assert trash.record_deleted([str(quoted / Q_JPG), str(quoted / Q_TXT)]) == 2
    ledger = (quoted / base.DELETED_FILE).read_bytes()
    buf = io.StringIO()
    em = Emitter(buf)
    try:
        for ignore in (False, True):
            base.set_ignore_deleted(ignore)
            # every file of the deleted work (another index / format, its caption), never another work
            assert base.secondary_deleted(quoted / Q_JPG, em) and base.secondary_deleted(str(quoted / Q_MP4), em)
            assert base.secondary_deleted(quoted / Q_TXT, em.side())
            assert not base.secondary_deleted(quoted / OWN_JPG, em) and not base.secondary_deleted(other / Q_JPG, em)
            assert base.take_revived() == [], "nothing is remembered for forget_redownloaded"
        # ... unlike the pasted work itself, which a single task brings back
        assert not base.file_exists(quoted / Q_MP4) and base.take_revived() == [str(quoted / Q_MP4)]
        assert not base.caption_exists(quoted / Q_TXT)
    finally:
        base.set_ignore_deleted(False)
    assert base.file_exists(quoted / Q_MP4) and base.caption_exists(quoted / Q_TXT)
    assert (quoted / base.DELETED_FILE).read_bytes() == ledger
    # the log line: once per task (the emitter and its side emitter share it), none without an emitter
    assert [e["msg"] for e in _evs(buf) if e["t"] == "log"] == [base.SECONDARY_DELETED_NOTE] == [
        "被引用 / 转发的原作之前已删除，未重新下载（直接粘贴它的链接可以重新下载）"]
    buf2 = io.StringIO()
    assert base.secondary_deleted(quoted / Q_JPG) and base.secondary_deleted(quoted / Q_JPG, Emitter(buf2))
    assert [e["msg"] for e in _evs(buf2)] == [base.SECONDARY_DELETED_NOTE], "the next task says it again"

    class Slotted:                                        # an emitter double that refuses attributes: every time
        __slots__ = ("lines",)

        def __init__(self):
            self.lines = []

        def log(self, msg, level="info"):
            self.lines.append(msg)

    d = Slotted()
    assert base.secondary_deleted(quoted / Q_JPG, d) and base.secondary_deleted(quoted / Q_JPG, d)
    assert d.lines == [base.SECONDARY_DELETED_NOTE] * 2
    assert (quoted / base.DELETED_FILE).read_bytes() == ledger


def test_a_single_task_brings_back_the_pasted_work_only(monkeypatch, og_tmp):
    """The worker turns IGNORE_DELETED on for a pasted link: the pasted work comes back and leaves 「已删除的作品」 (as
    before); a quoted / forwarded original the user deleted stays deleted, its record byte-identical."""
    from cozone.core import trash

    root = og_tmp / "dl"
    own, quoted = root / "x" / "fan", root / "x" / "artist"
    own.mkdir(parents=True)
    quoted.mkdir(parents=True)
    trash.record_deleted([str(own / OWN_JPG)])
    trash.record_deleted([str(quoted / Q_JPG), str(quoted / Q_MP4), str(quoted / Q_TXT)])
    ledger = (quoted / base.DELETED_FILE).read_bytes()
    seen = {}

    def body(spec, em):
        seen["ignore"] = base.IGNORE_DELETED
        p = own / OWN_JPG
        if not base.file_exists(p):                       # the pasted work: its record is ignored
            p.write_bytes(b"\xff\xd8" + bytes(32))
            em.add_total(1)
            em.file("ok", str(p))
        for q in (quoted / Q_JPG, quoted / Q_MP4):        # the quoted work: asked before each of its files ...
            if not base.secondary_deleted(q, em):
                q.write_bytes(b"\x00" * 8)
                em.add_total(1)
                em.file("ok", str(q))
        if not base.secondary_deleted(quoted / Q_TXT, em):   # ... and before its caption
            base.write_caption(quoted, Q_TXT[:-4], platform="X / Twitter", author="artist", date="20260201",
                               url=f"https://x.com/artist/status/{QUOTED}", text="被引用的原作")

    evs = _worker(monkeypatch, root, body, f"https://x.com/fan/status/{OWN}")
    assert seen["ignore"] is True and base.IGNORE_DELETED is False and base.take_revived() == []
    assert [Path(e["path"]).name for e in _files(evs)] == [OWN_JPG]
    assert [p.name for p in quoted.iterdir()] == [base.DELETED_FILE]
    assert (quoted / base.DELETED_FILE).read_bytes() == ledger
    assert not (own / base.DELETED_FILE).exists(), "the pasted work left 「已删除的作品」 (its only entry)"
    logs = [e["msg"] for e in evs if e["t"] == "log"]
    assert logs.count(base.SECONDARY_DELETED_NOTE) == 1
    assert "重新下载了之前删除到回收站的作品，已从「已删除的作品」中移除（1 条记录）" in logs

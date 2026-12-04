"""Subscription status (core/subscriptions.py, gui/subscriptions_dialog.py, MainWindow bookkeeping), offline.

* ``Subscription`` carries ``last_ok`` / ``fail_streak`` / ``last_error_kind`` / ``last_error``; old
  subscriptions.json files (and junk values) load as "never failed"
* ``SubscriptionStore.record_run(..., ok=False, error_kind, error)`` grows the streak, a success resets it
* the main window records a final FAILED / NEED_LOGIN task of a subscribed link with the task's ErrorKind and
  message (``TaskState.error_kind``), a DONE one resets the streak, and the 3rd consecutive failure raises
  one notice ("订阅「…」已连续 3 次失败（…）")
* the dialog: new columns, red / amber foreground from the palette (readable in dark mode), sorting,
  只看失败 filter, full error text in the tooltip

v0.11 (G2): share short links (``router.resolve_short`` is monkeypatched - no network) in the 订阅 window, on
右键 加入订阅 and in the input preview; tab links refused; a refresh of 500 subscriptions needs one classify per
subscription; names from the author folder; search / platform filter; the 「新 N」 pill; txt import / export;
the automatic batch notice (failures by kind, click → 只看失败), the first 需要登录 alert, the 7-day login
expiry alert (fake cookies.txt in the test's %APPDATA%), platforms held by core/login_guard, 部分失败 runs.

v0.12 (G4): several B站 合集 / 列表 / 收藏夹 of one UP主 are separate subscriptions, the
one-time move of their 「新」 sources to the new keys; 修改链接… (rename_folder replaced by doubles); 暂停 / 检查周期
/ 通知 in the window; the subscription's automatic name as ``TaskSpec.folder_hint``; the new fields round-trip.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QImage, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import login_guard, relocate, router
from cozone.core import scheduler as S
from cozone.core import subscriptions as SUBS
from cozone.core.errors import ErrorKind
from cozone.core.library import Library, library_file
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, FAILED, NEED_LOGIN, NEED_VERIFY, QUEUED, TaskState
from cozone.core.settings import Settings, subscriptions_file
from cozone.core.subscriptions import Subscription, SubscriptionStore, is_subscribable, kind_label, sub_key
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui import subscriptions_dialog as sd
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

IG = "https://www.instagram.com/nasa/"
TT = "https://www.tiktok.com/@scout2015"
TH = "https://www.threads.com/@zuck"


# ====================================================================== store
def test_subscription_from_dict_tolerates_old_and_junk(og_tmp):
    old = {"url": IG, "platform": "instagram", "ident": "nasa", "name": "NASA", "kind": "profile",
           "added": 1.0, "last_run": 2.0, "last_new": 7}
    s = Subscription.from_dict(old)
    assert (s.last_ok, s.fail_streak, s.last_error_kind, s.last_error) == (True, 0, "", "")
    junk = dict(old, last_ok=None, fail_streak="x", last_error_kind=None, last_error=5, future_field=1)
    s2 = Subscription.from_dict(junk)
    assert (s2.last_ok, s2.fail_streak, s2.last_error_kind, s2.last_error) == (True, 0, "", "5")
    s3 = Subscription.from_dict(dict(old, last_ok=0, fail_streak="3", last_error_kind="rate_limited", last_error="429"))
    assert (s3.last_ok, s3.fail_streak, s3.last_error_kind) == (False, 3, "rate_limited")
    # an old file loads, saves with the new fields, and loads again
    f = og_tmp / "subs.json"
    f.write_text(json.dumps([old]), "utf-8")
    store = SubscriptionStore.load(f)
    assert len(store) == 1 and store.items[0].last_ok is True
    store.save()
    data = json.loads(f.read_text("utf-8"))[0]
    assert set(data) >= {"last_ok", "fail_streak", "last_error_kind", "last_error", "last_new", "last_run"}
    assert SubscriptionStore.load(f).items[0].fail_streak == 0


def test_record_run_streak_semantics(og_tmp):
    store = SubscriptionStore(og_tmp / "subs.json")
    sub, created = store.add(IG, "NASA")
    assert created and sub.last_ok and sub.fail_streak == 0
    assert store.record_run("https://x.com/nasa/status/1", 1) is None, "not subscribed"
    t = 1_800_000_000.0
    assert store.record_run(IG, 0, t, ok=False, error_kind=ErrorKind.RATE_LIMITED, error="HTTP 429\nsecond line") is sub
    assert (sub.last_ok, sub.fail_streak, sub.last_error_kind, sub.last_run, sub.last_new) == (False, 1, "rate_limited", t, 0)
    assert sub.last_error == "HTTP 429\nsecond line"
    store.record_run(IG, 0, t + 1, ok=False, error_kind="transient", error="timeout")
    store.record_run(IG, 0, t + 2, ok=False, error_kind="transient", error="x" * 900)
    assert sub.fail_streak == 3 and sub.last_error_kind == "transient" and len(sub.last_error) == 500
    assert SubscriptionStore.load(store.path).items[0].fail_streak == 3, "persisted"
    store.record_run(IG, 5, t + 3)
    assert (sub.last_ok, sub.fail_streak, sub.last_error_kind, sub.last_error, sub.last_new) == (True, 0, "", "", 5)
    assert kind_label("rate_limited") == "限流" and kind_label(ErrorKind.NEED_LOGIN) == "需要登录"
    assert kind_label("permanent") == "链接失效或不存在" and kind_label("") == "失败" and kind_label("odd") == "odd"


def test_task_state_keeps_error_kind(fresh_appdata):
    st = TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir="x"), status=S.RUNNING)
    sched = S.Scheduler(lambda: (0, {}), lambda s: None, auto_retry=lambda: 0)
    try:
        sched.set_paused(True)
        sched.restore(st)
        sched._finish(st, ["HTTP 429"], False, kind=ErrorKind.RATE_LIMITED)
        assert st.status == FAILED and st.error_kind == "rate_limited"
        back = TaskState.from_dict(json.loads(json.dumps(st.to_dict())))
        assert back.error_kind == "rate_limited"
        assert TaskState.from_dict({"spec": st.to_dict()["spec"], "status": DONE}).error_kind == ""
        sched.retry(st.id)
        assert st.status == QUEUED and st.error_kind == "", "a retry clears it"
        st.status = S.RUNNING
        st.ok = 2
        sched._finish(st, [], False)
        assert st.status == DONE and st.error_kind == ""
    finally:
        sched.shutdown()


# ====================================================================== GUI
@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp, monkeypatch):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    w = MainWindow(s)
    w._set_paused(True)
    balloons: list = []
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: balloons.append((title, text)))
    w.balloons = balloons
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _finish(w, st, status, ok=0, kind="", message=""):
    st.status, st.ok, st.error_kind, st.message, st.ended = status, ok, kind, message, time.time()
    w.bridge.changed.emit(st)
    QApplication.processEvents()


def _subscribe_and_add(w, *urls):
    for u in urls:
        w.subs.add(u)
    added, skipped = w.update_subscriptions(list(w.subs.items))
    assert added == len(urls) and skipped == 0
    QApplication.processEvents()
    return {t.spec.url: t for t in w.sched.tasks.values()}


def test_window_records_failures_and_notifies_on_third(win):
    w = win
    tasks = _subscribe_and_add(w, IG, TT)
    ig, tt = tasks[IG], tasks[TT]
    sub = w.subs.find(IG)
    w.notices.clear()
    _finish(w, ig, FAILED, kind="rate_limited", message="HTTP 429 Too Many Requests")
    assert (sub.last_ok, sub.fail_streak, sub.last_error_kind, sub.last_error) == (False, 1, "rate_limited", "HTTP 429 Too Many Requests")
    assert w.notices.current == "" and w.balloons == [], "no notice before the 3rd failure"
    # a second DONE/FAILED notification of the same attempt is not recorded twice; a retry re-arms it
    _finish(w, ig, FAILED, kind="rate_limited", message="HTTP 429 Too Many Requests")
    assert sub.fail_streak == 1
    _finish(w, ig, QUEUED)
    _finish(w, ig, NEED_LOGIN, message="需要登录")          # no error_kind on the task -> implied need_login
    # (the message may carry core.cookies.need_login_hint's "（未配置登录 Cookie）" suffix)
    assert (sub.fail_streak, sub.last_error_kind) == (2, "need_login") and sub.last_error.startswith("需要登录")
    _finish(w, ig, QUEUED)
    w.hide()
    _finish(w, ig, FAILED, kind="transient", message="KeyError: 'items'")
    assert sub.fail_streak == 3
    expect = mw.SUB_STREAK_HINT.format(name="nasa", n=3, kind="网络或接口错误")
    assert w.notices.current == "订阅：" + expect, w.notices.current
    assert w.balloons == [("订阅", expect)], "hidden window: tray balloon too"
    assert w.notices.history[-1][3] == "warn"
    # a 4th failure: streak grows, no second notice
    _finish(w, ig, QUEUED)
    _finish(w, ig, FAILED, kind="transient", message="again")
    assert sub.fail_streak == 4 and len(w.balloons) == 1
    # the other subscription is untouched; a success resets everything
    assert w.subs.find(TT).fail_streak == 0
    _finish(w, ig, QUEUED)
    _finish(w, ig, DONE, ok=6)
    assert (sub.last_ok, sub.fail_streak, sub.last_error_kind, sub.last_error, sub.last_new) == (True, 0, "", "", 6)
    _finish(w, tt, FAILED, message="no kind at all")
    assert w.subs.find(TT).last_error_kind == "transient", "FAILED without a kind counts as transient"
    # persisted
    saved = {d["url"]: d for d in json.loads(subscriptions_file().read_text("utf-8"))}
    assert saved[IG]["fail_streak"] == 0 and saved[TT]["fail_streak"] == 1 and saved[TT]["last_ok"] is False
    # a failed task that is not a subscription changes nothing
    n = len(json.loads(subscriptions_file().read_text("utf-8")))
    w.input.setPlainText("https://x.com/nasa/status/123")
    w._add_tasks()
    QApplication.processEvents()
    x = [t for t in w.sched.tasks.values() if t.spec.platform == "x"][0]
    _finish(w, x, FAILED, kind="permanent", message="404")
    assert len(json.loads(subscriptions_file().read_text("utf-8"))) == n and w.subs.find(TT).fail_streak == 1


def test_dialog_columns_colours_filter_and_sorting(win):
    w = win
    for u, name in ((IG, "NASA"), (TT, "scout"), (TH, "zuck")):
        w.subs.add(u, name)
    t = 1_800_000_000.0
    w.subs.record_run(IG, 4, t)                                                    # ok
    for i in range(3):                                                             # red
        w.subs.record_run(TT, 0, t + i, ok=False, error_kind="rate_limited", error="HTTP 429 line1\nline2 " + "y" * 200)
    w.subs.record_run(TH, 0, t + 5, ok=False, error_kind="need_login", error="login wall")   # amber
    w._open_subscriptions()
    dlg = w._subs_dlg
    assert dlg is not None and dlg.isVisible()
    heads = [dlg.table.horizontalHeaderItem(c).text() for c in range(dlg.table.columnCount())]
    assert heads == ["平台", "类型", "名称", "添加时间", "上次更新", "上次新增", "连续失败", "最近错误", "下载内容",
                     "下次检查", "链接"], "v0.12: 下次检查 before 链接"
    assert heads[2] == "名称" and heads[5] == "上次新增", "existing column positions are stable"
    assert dlg.table.isSortingEnabled()
    rows = {dlg.table.item(r, sd.COL_NAME).text(): r for r in range(dlg.table.rowCount())}
    assert set(rows) == {"NASA", "scout", "zuck"}
    assert [dlg.table.item(r, sd.COL_NAME).text() for r in range(3)] == ["NASA", "scout", "zuck"], "default: added order"
    nasa, scout, zuck = rows["NASA"], rows["scout"], rows["zuck"]
    assert dlg.table.item(nasa, sd.COL_NEW).text() == "4 个文件" and dlg.table.item(nasa, sd.COL_STREAK).text() == ""
    assert dlg.table.item(nasa, sd.COL_ERROR).text() == ""
    assert dlg.table.item(scout, sd.COL_NEW).text() == "失败" and dlg.table.item(scout, sd.COL_STREAK).text() == "3"
    err_cell = dlg.table.item(scout, sd.COL_ERROR)
    assert err_cell.text().startswith("限流：HTTP 429 line1") and "\n" not in err_cell.text() and len(err_cell.text()) <= 120
    assert err_cell.toolTip() == "限流：HTTP 429 line1\nline2 " + "y" * 200, "tooltip = full text"
    assert dlg.table.item(zuck, sd.COL_STREAK).text() == "1" and dlg.table.item(zuck, sd.COL_ERROR).text() == "需要登录：login wall"
    assert "请检查链接或登录状态" in dlg.table.item(scout, sd.COL_STREAK).toolTip()
    # colours: red for >= 3, amber for 1-2, default otherwise; derived from the palette (dark -> brighter)
    red, amber = sd.status_colors(dlg.palette())
    assert dlg.table.item(scout, sd.COL_NAME).foreground().color() == red
    assert dlg.table.item(scout, sd.COL_URL).foreground().color() == red, "the whole row"
    assert dlg.table.item(zuck, sd.COL_NAME).foreground().color() == amber
    assert dlg.table.item(nasa, sd.COL_NAME).foreground().color() != red
    dark = QPalette()
    dark.setColor(QPalette.Base, QColor("#1e1e1e"))
    red_d, amber_d = sd.status_colors(dark)
    light = QPalette()
    light.setColor(QPalette.Base, QColor("#ffffff"))
    red_l, amber_l = sd.status_colors(light)
    assert red_d.lightness() > red_l.lightness() and amber_d.lightness() > amber_l.lightness()
    assert red_d.lightness() > 110 and amber_d.lightness() > 110, "readable on a dark base"
    assert red_l.lightness() < 140 and amber_l.lightness() < 140, "readable on a light base"
    # 只看失败
    dlg.cb_failed.setChecked(True)
    assert dlg.table.isRowHidden(nasa) and not dlg.table.isRowHidden(scout) and not dlg.table.isRowHidden(zuck)
    assert [s.name for s in dlg.visible_subscriptions()] == ["scout", "zuck"]
    assert dlg.status.text() == "失败的订阅：2 / 3"
    w.subs.record_run(TT, 2, t + 10)                        # scout recovers -> hidden by the filter after refresh
    dlg.refresh()
    assert [s.name for s in dlg.visible_subscriptions()] == ["zuck"]
    dlg.cb_failed.setChecked(False)
    assert not any(dlg.table.isRowHidden(r) for r in range(3))
    # sorting by 连续失败 (numeric), descending puts the failing one first; refresh keeps the sort
    w.subs.record_run(TT, 0, t + 11, ok=False, error_kind="transient", error="e")
    w.subs.record_run(TT, 0, t + 12, ok=False, error_kind="transient", error="e")
    dlg.refresh()
    dlg.table.sortItems(sd.COL_STREAK, Qt.DescendingOrder)
    assert [dlg.table.item(r, sd.COL_NAME).text() for r in range(3)] == ["scout", "zuck", "NASA"]
    dlg.refresh()
    assert [dlg.table.item(r, sd.COL_NAME).text() for r in range(3)] == ["scout", "zuck", "NASA"], "sort survives refresh"
    dlg.table.sortItems(sd.COL_NEW, Qt.DescendingOrder)          # numeric: 4 files > failed (-1); ties keep order
    assert dlg.table.item(0, sd.COL_NAME).text() == "NASA"
    assert {dlg.table.item(1, sd.COL_NAME).text(), dlg.table.item(2, sd.COL_NAME).text()} == {"scout", "zuck"}
    dlg.table.sortItems(sd.COL_NAME, Qt.AscendingOrder)
    assert [dlg.table.item(r, sd.COL_NAME).text() for r in range(3)] == ["NASA", "scout", "zuck"]
    # the selection and the UserRole key survive sorting: _sub_at maps a (sorted) row back to the subscription
    dlg.table.selectRow(1)
    assert [s.name for s in dlg._selected()] == ["scout"]
    dlg.table.sortItems(sd.COL_NAME, Qt.DescendingOrder)
    assert [s.name for s in dlg._selected()] == ["scout"]
    dlg.close()
    QApplication.processEvents()


# ====================================================================== v0.11 helpers
DY = "https://www.douyin.com/user/MS4wLjABAAAAdy1"
DY_SHARE = "https://www.iesdouyin.com/share/user/MS4wLjABAAAAshare?sec_uid=MS4wLjABAAAAshare&from_ssr=1"
BL = "https://space.bilibili.com/12345"
SHORTS = {
    "https://v.douyin.com/AbCdE/": DY_SHARE,                                          # a profile
    "https://v.douyin.com/Video1/": "https://www.iesdouyin.com/share/video/7300000000000000001/?region=CN",
    "https://b23.tv/likes1": "https://space.bilibili.com/12345/audio",                # a tab we do not download
    "https://b23.tv/up1": BL,
}


def fake_resolve(calls: list):
    """router.resolve_short without the network: SHORTS, anything else fails like a dead connection."""
    def resolve(url, proxy=None, timeout=15, **kwargs):
        calls.append(url)
        if url not in SHORTS:
            raise ConnectionError("offline")
        return SHORTS[url]
    return resolve


def pump(pred, timeout: float = 5.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _end(w, st, status, ok=0, fail=0, kind="", message="", folder=""):
    st.status, st.ok, st.fail, st.error_kind, st.message, st.ended = status, ok, fail, kind, message, time.time()
    if folder:
        st.folder = folder
    w.bridge.changed.emit(st)
    QApplication.processEvents()


def _cookie_file(appdir, platform: str, lines: list) -> None:
    """A login-helper cookies.txt (Netscape) with (domain, name, expiry) lines - the values are dummies."""
    d = appdir / "cookies"
    d.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{dom}\tTRUE\t/\tTRUE\t{int(exp)}\t{name}\tx\n" for dom, name, exp in lines)
    (d / f"{platform}.txt").write_text("# Netscape HTTP Cookie File\n" + body, "utf-8")


# ====================================================================== v0.11: share short links
def test_short_links_are_judged_by_their_target():
    assert is_subscribable("https://v.douyin.com/AbCdE/") and is_subscribable("https://b23.tv/up1")
    assert is_subscribable("https://xhslink.com/o/abc") and is_subscribable("http://t.cn/A6abc")
    assert not is_subscribable("https://t.co/abc") and not is_subscribable("https://www.instagram.com/share/reel/x/")
    assert not is_subscribable(DY + "?showTab=like") and not is_subscribable("https://www.tiktok.com/@a/liked")
    assert is_subscribable(DY + "?showTab=post") and is_subscribable(TT)
    assert SUBS.subscribe_problem("https://www.tiktok.com/@a/reposts") == "暂不支持订阅「转发」列表，只能订阅作品页"
    assert SUBS.subscribe_problem("https://x.com/nasa/status/1") == SUBS.WHY_SINGLE
    store = SubscriptionStore()
    assert store.add(DY + "?showTab=like") == (None, False), "a tab link is never subscribed"
    assert store.add("https://v.douyin.com/AbCdE/") == (None, False), "a short link is resolved first"
    # a b23.tv video share lands on festival/…?bvid=BV… (seen live, 2026-11): one video, not a list to follow
    fest = "https://www.bilibili.com/festival/musicgala2022?bvid=BV1wP4y1P72h"
    assert SUBS.subscribe_problem(fest) == SUBS.WHY_SINGLE and store.add(fest) == (None, False)
    assert not is_subscribable(fest) and SUBS.subscribe_problem("https://www.bilibili.com/festival/2024bnj") == ""
    # (review) a 「播放全部」 playlist page keeps the playing video's bvid= in its address: still a list
    for lst in ("https://www.bilibili.com/list/3546557123512345?sid=2111111&desc=1&oid=113&bvid=BV1xx411c7mD",
                "https://www.bilibili.com/list/ml1234567?oid=113&bvid=BV1xx411c7mD"):
        assert SUBS.subscribe_problem(lst) == "" and is_subscribable(lst), lst


def test_resolve_link_follows_short_links_without_network(monkeypatch):
    calls: list = []
    monkeypatch.setattr(router, "resolve_short", fake_resolve(calls))
    assert SUBS.resolve_link("https://v.douyin.com/AbCdE/") == (DY_SHARE, "")
    assert SUBS.resolve_link("https://v.douyin.com/Video1/")[1] == SUBS.WHY_SINGLE
    assert SUBS.resolve_link("https://b23.tv/likes1")[1] == "暂不支持订阅「音频」列表，只能订阅作品页"
    assert SUBS.resolve_link("https://xhslink.com/o/broken") == ("https://xhslink.com/o/broken",
                                                                  "无法解析短链接（ConnectionError）")
    assert SUBS.resolve_link(TT) == (TT, "") and len(calls) == 4, "a normal link is not fetched"
    monkeypatch.setattr(router, "resolve_short", lambda url, proxy=None: url)        # no redirect at all
    assert "无法解析短链接" in SUBS.resolve_link("https://b23.tv/up1")[1]


def test_dialog_resolves_share_short_links_in_the_background(win, monkeypatch):
    calls: list = []
    monkeypatch.setattr(router, "resolve_short", fake_resolve(calls))
    w = win
    dlg = w._open_subscriptions()
    dlg.add_box.setPlainText("看看这个作者 https://v.douyin.com/AbCdE/ 复制打开抖音\n"
                             "https://v.douyin.com/Video1/\n"
                             "https://b23.tv/likes1\n"
                             "https://xhslink.com/o/broken\n"
                             "https://www.tiktok.com/@scout2015/liked\n"
                             f"{TT}\n")
    dlg._add_from_box()
    # right away: the TikTok profile is added, its 喜欢 tab refused, four short links are being resolved
    assert w.subs.find(TT) is not None and len(w.subs) == 1
    assert "正在解析 4 个分享短链接" in dlg.status.text() and "暂不支持订阅「喜欢」列表" in dlg.status.text()
    assert pump(lambda: dlg.resolving == 0 and dlg.status.text().startswith("分享短链接："))
    assert sorted(calls) == sorted(["https://v.douyin.com/AbCdE/", "https://v.douyin.com/Video1/",
                                    "https://b23.tv/likes1", "https://xhslink.com/o/broken"])
    dy = w.subs.find(DY_SHARE)
    assert dy is not None and (dy.platform, dy.kind, dy.ident) == ("douyin", "profile", "MS4wLjABAAAAshare")
    assert dy.url == DY_SHARE and len(w.subs) == 2, "subscribed under the resolved profile link"
    assert dlg.table.rowCount() == 2
    status, tip = dlg.status.text(), dlg.status.toolTip()
    assert "新增 1 个订阅" in status and "3 个不能订阅" in status and "留在输入框" in status
    assert "https://v.douyin.com/Video1/：单个作品不能订阅" in tip
    assert "https://b23.tv/likes1：暂不支持订阅「音频」列表" in tip
    assert "https://xhslink.com/o/broken：无法解析短链接（ConnectionError）" in tip
    # every refused line stays in the box; the accepted ones are gone
    assert dlg.add_box.toPlainText().splitlines() == ["https://v.douyin.com/Video1/", "https://b23.tv/likes1",
                                                      "https://xhslink.com/o/broken",
                                                      "https://www.tiktok.com/@scout2015/liked"]
    # the same share link again is the existing subscription (duplicate check on the resolved link)
    dlg.add_box.setPlainText("https://v.douyin.com/AbCdE/")
    dlg._add_from_box()
    assert pump(lambda: dlg.resolving == 0 and "1 个已在列表中" in dlg.status.text())
    assert len(w.subs) == 2 and dlg.add_box.toPlainText() == ""
    dlg.close()
    QApplication.processEvents()


def test_right_click_subscribe_resolves_short_link_tasks(win, monkeypatch):
    calls: list = []
    monkeypatch.setattr(router, "resolve_short", fake_resolve(calls))
    w = win

    def mk(u, p):
        return w.sched.add(TaskSpec(url=u, platform=p, kind="short", out_dir=w.s.out_dir))

    a = mk("https://v.douyin.com/AbCdE/", "douyin")
    b = mk("https://b23.tv/up1", "bilibili")
    c = mk("https://v.douyin.com/Video1/", "douyin")
    # the worker resolved b already: the target in its log is used, no request is made for it
    b.logs += [("12:00:00", "info", "解析短链接: https://b23.tv/up1"), ("12:00:01", "info", f"→ {BL}")]
    assert w._subscribe_tasks([a, b, c]) == 1
    assert w.subs.find(BL) is not None
    assert "已加入 1 个订阅" in w.notices.current and "正在解析 2 个分享短链接" in w.notices.current
    assert pump(lambda: w.notices.current.startswith("分享短链接："))
    assert sorted(calls) == ["https://v.douyin.com/AbCdE/", "https://v.douyin.com/Video1/"]
    assert w.subs.find(DY_SHARE) is not None and len(w.subs) == 2
    assert "已加入 1 个订阅" in w.notices.current and "1 个不能订阅（单个作品不能订阅" in w.notices.current
    assert w.notices.level == "warn"
    # again: already subscribed (the target found the first time is remembered, no new request)
    n = len(calls)
    assert w._subscribe_tasks([a]) == 0 and len(calls) == n
    assert "所选主页已经在订阅列表中" in w.notices.current
    # (review) the worker already logged a single video as the target: refused with the reason, never reported as
    # "already subscribed"; a login wall in the log is not taken for a target (resolved again instead)
    d = mk("https://v.douyin.com/Video2/", "douyin")
    d.logs += [("12:00:00", "info", "解析短链接: https://v.douyin.com/Video2/"),
               ("12:00:01", "info", "→ https://www.iesdouyin.com/share/video/7300000000000000002/")]
    assert w._subscribe_tasks([d]) == 0 and len(calls) == n and len(w.subs) == 2
    assert w.notices.current.startswith("1 个不能订阅（单个作品不能订阅") and w.notices.level == "warn"
    assert "已经在订阅列表中" not in w.notices.current
    e = mk("https://v.douyin.com/Wall1/", "douyin")
    e.logs += [("12:00:01", "info", "→ https://www.douyin.com/passport/web/login")]
    assert w._subscribe_tasks([e]) == 0 and "正在解析 1 个分享短链接" in w.notices.current
    assert pump(lambda: w.notices.current.startswith("分享短链接："))
    assert calls[-1] == "https://v.douyin.com/Wall1/"


def test_dialog_closed_while_resolving_hands_the_links_to_the_main_window(win, monkeypatch):
    """(review) a share link pasted just before 关闭 is still subscribed: the window hands what it was resolving to
    the main window, which reports the result as a notice."""
    w = win
    calls: list = []
    gate = threading.Event()

    def slow(url, proxy=None, timeout=15):
        calls.append(url)
        gate.wait(10)                             # bounded: a failing test never leaves a thread spinning
        return SHORTS[url]

    monkeypatch.setattr(router, "resolve_short", slow)
    dlg = w._open_subscriptions()
    dlg.add_box.setPlainText("https://v.douyin.com/AbCdE/")
    dlg._add_from_box()
    assert dlg.resolving == 1 and len(w.subs) == 0
    dlg.close()                                   # still resolving
    QApplication.processEvents()
    assert w._subs_dlg is None
    gate.set()
    assert pump(lambda: w.subs.find(DY_SHARE) is not None and w.notices.current.startswith("分享短链接："))
    assert "已加入 1 个订阅" in w.notices.current and len(w.subs) == 1
    QTest.qWait(100)                              # the window's own (late) result adds nothing twice
    assert len(w.subs) == 1 and "已加入 1 个订阅" in w.notices.current


def test_input_preview_names_the_target_of_a_short_link(win, monkeypatch):
    calls: list = []
    monkeypatch.setattr(router, "resolve_short", fake_resolve(calls))
    w = win
    w.input.setPlainText("https://v.douyin.com/AbCdE/\nhttps://b23.tv/likes1")
    w._preview_links()
    # (v0.17: two links are counted; each one's label is in the tooltip)
    assert "抖音·短链接，目标尚未解析" in w.preview.toolTip() and calls == []
    QTest.qWait(800)
    assert calls == [] and not w.sched.tasks, 'passive preview never resolves'
    w._resolve_preview_shorts()  # explicit resolve-only; never a timer or a subscription admission
    assert pump(lambda: "抖音·主页" in w.preview.toolTip(), timeout=5), w.preview.toolTip()
    w._preview_links()
    assert w._preview_full == "识别到 2 个链接（⚠ 1 个不支持）：抖音 主页 1"
    assert "抖音·主页  " in w.preview.toolTip() and "哔哩哔哩·主页（音频，不支持）  " in w.preview.toolTip()
    assert sorted(calls) == ["https://b23.tv/likes1", "https://v.douyin.com/AbCdE/"]
    # once per link: editing the text does not resolve again
    w.input.setPlainText("https://v.douyin.com/AbCdE/")
    w._preview_links()
    assert w._preview_full == "识别到：抖音·主页"
    QTest.qWait(700)
    assert len(calls) == 2
    # 开始下载: the short link of a profile that is already being downloaded is a duplicate
    w.sched.add(TaskSpec(url=DY_SHARE, platform="douyin", kind="profile", out_dir=w.s.out_dir))
    n = len(w.sched.tasks)
    w._add_tasks()
    assert len(w.sched.tasks) == n
    receipt = w._input_controller_obj().receipt
    assert len(receipt.items) == 1 and receipt.items[0].status == 'already_queued'
    assert receipt.items[0].task_id == next(iter(w.sched.tasks))


# ====================================================================== v0.11: the window at scale, names, filters
def test_refresh_needs_one_classify_per_subscription(win, monkeypatch):
    w = win
    for i in range(500):
        w.subs.items.append(Subscription(url=f"https://www.tiktok.com/@user{i:03d}", platform="tiktok",
                                         ident=f"user{i:03d}", name=f"user{i:03d}", added=1000.0 + i))
    w.subs.save()
    calls = [0]
    real = SUBS.classify

    def counting(url):
        calls[0] += 1
        return real(url)

    monkeypatch.setattr(SUBS, "classify", counting)
    t0 = time.perf_counter()
    dlg = w._open_subscriptions()
    first = time.perf_counter() - t0
    assert dlg.table.rowCount() == 500
    assert calls[0] <= 500, f"{calls[0]} classify calls for 500 subscriptions (keys are cached)"
    calls[0] = 0
    t0 = time.perf_counter()
    dlg.refresh()
    again = time.perf_counter() - t0
    dlg.cb_failed.setChecked(True)
    dlg.cb_failed.setChecked(False)
    dlg.search.setText("user42")
    assert sorted(s.name for s in dlg.visible_subscriptions()) == [f"user42{i}" for i in range(10)]
    dlg.table.selectRow(dlg.row_of(dlg.visible_subscriptions()[3]))
    assert [s.name for s in dlg._selected()] == [dlg.visible_subscriptions()[3].name]
    assert calls[0] == 0, "a refresh / filter / selection of known subscriptions classifies nothing"
    print(f"500 subscriptions: open {first * 1000:.0f} ms, refresh {again * 1000:.0f} ms")
    assert again < 5.0
    dlg.close()
    QApplication.processEvents()


def test_names_are_filled_in_from_the_author_folder(win):
    w = win
    sub, _ = w.subs.add(DY)
    col, _ = w.subs.add("https://space.bilibili.com/777/favlist?fid=99")
    assert sub.name == "MS4wLjABAAAAdy1" and not sub.name_auto
    w.update_subscriptions([sub, col])
    tasks = {t.spec.url: t for t in w.sched.tasks.values()}
    st = tasks[DY]
    out = w.s.out_dir
    _end(w, st, DONE, ok=3, folder=os.path.join(out, "douyin", "小明"))
    assert sub.name == "小明" and sub.name_auto
    # the author renamed himself: an automatic name follows
    _end(w, st, QUEUED)
    _end(w, st, DONE, ok=1, folder=os.path.join(out, "douyin", "小明同学"))
    assert sub.name == "小明同学"
    # (review) a run that knew no nickname saves under the sec_uid: the name found before stays
    _end(w, st, QUEUED)
    _end(w, st, DONE, ok=1, folder=os.path.join(out, "douyin", "MS4wLjABAAAAdy1"))
    assert sub.name == "小明同学" and sub.name_auto
    # a name the user typed is never replaced
    w.subs.rename(sub.key, "我关注的小明")
    assert not sub.name_auto
    _end(w, st, QUEUED)
    _end(w, st, DONE, ok=1, folder=os.path.join(out, "douyin", "别的名字"))
    assert sub.name == "我关注的小明"
    # a collection: author / list; a folder outside <out>/<platform> or an engine fallback name: untouched
    _end(w, tasks[col.url], DONE, ok=2, folder=os.path.join(out, "bilibili", "某UP主", "收藏_好歌"))
    assert col.name == "某UP主 / 收藏_好歌"
    assert SUBS.author_folder_name(os.path.join("D:\\", "elsewhere", "x"), out, "douyin") == ""
    assert SUBS.author_folder_name(os.path.join(out, "instagram", "_embed"), out, "instagram") == ""
    # (review) the B站 engine's fallback folders (yt-dlp list pages land in 其他) are no author names
    for fb in ("其他", "番剧", "未知UP主", "收藏夹"):
        assert SUBS.author_folder_name(os.path.join(out, "bilibili", fb), out, "bilibili", "collection") == "", fb
    saved = {d["url"]: d for d in json.loads(subscriptions_file().read_text("utf-8"))}
    assert saved[DY]["name"] == "我关注的小明" and saved[DY]["name_auto"] is False


def test_search_platform_filter_and_double_click(win, monkeypatch):
    w = win
    for u, name in ((IG, "NASA"), (TT, "scout"), (TH, "zuck")):
        w.subs.add(u, name)
    dlg = w._open_subscriptions()
    dlg.search.setText("SCO")
    assert [s.name for s in dlg.visible_subscriptions()] == ["scout"] and dlg.status.text() == "显示 1 / 3 个订阅"
    dlg.search.setText("instagram")                          # the link / platform match too
    assert [s.name for s in dlg.visible_subscriptions()] == ["NASA"]
    dlg.search.clear()
    assert dlg.status.text() == "" and len(dlg.visible_subscriptions()) == 3
    dlg.platform_filter.setCurrentIndex(dlg.platform_filter.findData("threads"))
    assert [s.name for s in dlg.visible_subscriptions()] == ["zuck"]
    w.subs.record_run(TT, 0, ok=False, error_kind="rate_limited", error="429")
    dlg.show_only_failed()                                   # the batch notice / balloon: other filters cleared
    assert dlg.cb_failed.isChecked() and dlg.platform_filter.currentIndex() == 0 and dlg.search.text() == ""
    dlg.refresh()
    assert [s.name for s in dlg.visible_subscriptions()] == ["scout"] and dlg.status.text() == "失败的订阅：1 / 3"
    dlg.cb_failed.setChecked(False)
    # double click: on 名称 it renames (no browser), elsewhere it opens the profile
    opened: list = []
    clicked: list = []
    monkeypatch.setattr(sd.QDesktopServices, "openUrl", lambda u: opened.append(u.toString()))
    dlg.table.doubleClicked.connect(lambda idx: clicked.append(idx.column()))
    QApplication.processEvents()
    row = dlg.row_of(w.subs.find(IG))
    name_rect = dlg.table.visualRect(dlg.table.model().index(row, sd.COL_NAME))
    QTest.mouseClick(dlg.table.viewport(), Qt.LeftButton, Qt.NoModifier, name_rect.center())   # Qt 6: a dclick
    QTest.mouseDClick(dlg.table.viewport(), Qt.LeftButton, Qt.NoModifier, name_rect.center())  # needs a press first
    QApplication.processEvents()
    assert clicked == [sd.COL_NAME], "the double click reached the table"
    assert opened == [], "double-clicking the name must not open the browser"
    assert dlg.table.state() == dlg.table.State.EditingState, "... it starts renaming"
    QTest.keyClick(dlg.table.focusWidget() or dlg.table, Qt.Key_Escape)
    QApplication.processEvents()
    row = dlg.row_of(w.subs.find(IG))
    other = dlg.table.visualRect(dlg.table.model().index(row, sd.COL_LAST_RUN))
    QTest.mouseClick(dlg.table.viewport(), Qt.LeftButton, Qt.NoModifier, other.center())
    QTest.mouseDClick(dlg.table.viewport(), Qt.LeftButton, Qt.NoModifier, other.center())
    QApplication.processEvents()
    assert opened == [IG]
    dlg.close()
    QApplication.processEvents()


def test_new_pill_click_opens_that_subscriptions_new_works(win, monkeypatch):
    w = win
    ig, _ = w.subs.add(IG, "NASA")
    tt, _ = w.subs.add(TT, "scout")
    monkeypatch.setattr(w, "_sub_new_counts", lambda: {ig.key: 3})
    opened: list = []
    monkeypatch.setattr(w, "_open_library_new", lambda src=None: opened.append(src))
    dlg = w._open_subscriptions()
    QApplication.processEvents()
    assert dlg.unseen_of(ig) == 3 and dlg.unseen_of(tt) == 0
    row = dlg.row_of(ig)
    rect = dlg.table.visualRect(dlg.table.model().index(row, sd.COL_NAME))
    QTest.mouseClick(dlg.table.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(rect.left() + 6, rect.center().y()))
    QApplication.processEvents()
    assert opened == [], "a click on the name itself only selects the row"
    QTest.mouseClick(dlg.table.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(rect.right() - 8, rect.center().y()))
    QApplication.processEvents()
    assert opened == [sub_key(IG)], "the pill opens 已下载内容 on this subscription's new works"
    assert dlg.status.text() == "已打开「NASA」的新作品（3 条）"
    # the same from the context menu (disabled without new works)
    m = dlg.context_menu_for([ig])
    act = next(a for a in m.actions() if a.text().startswith("查看新作品"))
    assert act.text() == "查看新作品（3）" and act.isEnabled()
    act.trigger()
    assert opened == [sub_key(IG)] * 2
    m.deleteLater()
    m2 = dlg.context_menu_for([tt])
    assert not next(a for a in m2.actions() if a.text().startswith("查看新作品")).isEnabled()
    m2.deleteLater()
    dlg.close()
    QApplication.processEvents()


def test_export_and_import_txt(win, og_tmp):
    w = win
    w.subs.add(IG, "NASA")
    w.subs.add(TT)                                           # still named by its id: no "# name" written
    dlg = w._open_subscriptions()
    f = og_tmp / "subs.txt"
    assert dlg.export_to(f) == 2
    lines = f.read_text("utf-8").splitlines()
    assert lines[0].startswith("#") and lines[1:] == [f"{IG}  # NASA", TT]
    # into an empty list (another computer): names come back, a refused line stays in the box
    w.subs.remove([s.key for s in w.subs.items])
    dlg.refresh()
    f.write_text(f.read_text("utf-8") + "https://www.instagram.com/p/ABC123/  # 一个帖子\n不是链接\n", "utf-8")
    assert dlg.import_from(f) == (2, 0, 1)
    assert w.subs.find(IG).name == "NASA" and w.subs.find(TT).name == "scout2015"
    assert dlg.status.text().startswith("从 subs.txt 导入：新增 2 个订阅") and "1 个不能订阅" in dlg.status.text()
    assert dlg.add_box.toPlainText() == "https://www.instagram.com/p/ABC123/  # 一个帖子"
    assert dlg.import_from(f) == (0, 2, 1)
    assert dlg.table.rowCount() == 2
    # (review) a long list is written once, not once per line; a big file picked by mistake is not read
    big = og_tmp / "many.txt"
    big.write_text("\n".join(f"https://www.tiktok.com/@many{i:03d}" for i in range(300)), "utf-8")
    saves = [0]
    real_save = w.subs.save
    w.subs.save = lambda: (saves.__setitem__(0, saves[0] + 1), real_save())
    try:
        assert dlg.import_from(big) == (300, 0, 0) and saves[0] == 1
    finally:
        del w.subs.save
    assert len(SubscriptionStore.load(subscriptions_file())) == 302
    huge = og_tmp / "video.txt"
    with open(huge, "wb") as fh:
        fh.truncate(sd.IMPORT_MAX_BYTES + 1)
    assert dlg.import_from(huge) == (0, 0, 0) and "太大" in dlg.status.text()
    dlg.close()
    QApplication.processEvents()


# ====================================================================== v0.11: unattended runs
def test_auto_batch_notice_counts_failures_and_opens_the_failed_ones(win, monkeypatch):
    w = win
    th2 = "https://www.threads.com/@mosseri"
    for u in (IG, TT, TH, th2, BL):
        w.subs.add(u)
    login_opened: list = []
    monkeypatch.setattr(w, "_open_login_manager", lambda: login_opened.append(1))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (5, 0)
    t = {x.spec.url: x for x in w.sched.tasks.values()}
    w.balloons.clear()
    _end(w, t[IG], FAILED, kind="rate_limited", message="HTTP 429")
    # the first 需要登录 of the batch is reported right away, with a 登录… action and a balloon
    _end(w, t[TH], NEED_LOGIN, message="需要登录")
    alert = MS.AUTO_LOGIN_ALERT.format(platform="Threads", hint="（未配置登录 Cookie）")
    assert w.notices.current == "订阅：" + alert and w.notices.action_labels == [MS.ACTION_LOGIN]
    assert w.balloons == [("订阅", alert)] and w._tray_route == MS.TRAY_ROUTE_LOGIN
    w.hide()
    w.tray.messageClicked.emit()
    QApplication.processEvents()
    assert login_opened == [1] and w.isVisible()
    _end(w, t[th2], NEED_LOGIN, message="需要登录")
    assert len(w.balloons) == 1, "only the first 需要登录 of a batch alerts"
    _end(w, t[TT], DONE, ok=3, fail=2)                       # 部分失败
    _end(w, t[BL], DONE, ok=1)
    text = MS.AUTO_DONE.format(subs=5, files=4) + "；4 个订阅失败（限流 1、需要登录 2、其它 1）"
    assert w.notices.current == text and w.notices.level == "warn"
    assert w.notices.action_labels == [MS.ACTION_FAILED]
    assert w.balloons[-1] == (MS.AUTO_FAIL_TITLE,
                              "5 个订阅中 4 个失败（限流 1、需要登录 2、其它 1）。点击这里查看失败的订阅。")
    assert w._tray_route == MS.TRAY_ROUTE_SUBS_FAILED and w._auto_batch == set()
    # the notice's action and the balloon both open the 订阅 window on 只看失败
    assert w.notices.trigger_action(0)
    dlg = w._subs_dlg
    assert dlg is not None and dlg.isVisible() and dlg.cb_failed.isChecked()
    assert {s.url for s in dlg.visible_subscriptions()} == {IG, TT, TH, th2}
    dlg.cb_failed.setChecked(False)
    dlg.platform_filter.setCurrentIndex(1)
    w.hide()
    w.tray.messageClicked.emit()
    QApplication.processEvents()
    assert w.isVisible() and dlg.cb_failed.isChecked() and dlg.platform_filter.currentIndex() == 0
    assert w._tray_route is None
    # the partial run is recorded as such
    tt = w.subs.find(TT)
    assert (tt.outcome, tt.last_new, tt.fail_streak, tt.last_error_kind) == ("partial", 3, 0, "partial")
    dlg.close()
    QApplication.processEvents()


def test_login_problems_of_quiet_subscriptions_reach_the_bar_once_a_day(win, fresh_appdata):
    """(final review lifecycle-7) A platform whose subscriptions all have 通知 off: 「登录即将过期或已过期」 and the
    batch's 「需要登录」 alert reach the bar once a day (no balloon) - they used to come back with every batch; a loud
    subscription of that platform added later the same day still gets its balloon."""
    w = win
    now = time.time()
    w._clock = lambda: now
    _cookie_file(fresh_appdata, "douyin", [(".douyin.com", "sessionid", now + 3 * 86400 + 3600)])
    dy, _ = w.subs.add(DY)
    w.subs.set_notify([dy.key], False)
    w.balloons.clear()
    for _ in range(4):                                       # four hourly batches the same day
        for x in list(w.sched.tasks.values()):
            w.sched.remove(x.id)
        dy.fail_streak, dy.last_ok = 0, True                 # (no back-off in between)
        assert w.update_subscriptions([dy], auto=True)[0] == 1
        (t,) = list(w.sched.tasks.values())
        _finish(w, t, NEED_LOGIN, message="需要登录")
    assert w.notices.count_of(MS.EXPIRY_KEY) == 1 and w.notices.count_of("login:douyin") == 1, w.notices.texts()
    assert w.balloons == []
    # the next day: once more
    w._clock = lambda: now + 86400 + 60
    for x in list(w.sched.tasks.values()):
        w.sched.remove(x.id)
    w.update_subscriptions([dy], auto=True)
    assert w.notices.count_of(MS.EXPIRY_KEY) == 2 and w.balloons == []
    # a loud subscription of the platform the same day: its balloon
    loud, _ = w.subs.add("https://www.douyin.com/user/MS4wLjABAAAAloud")
    for x in list(w.sched.tasks.values()):
        w.sched.remove(x.id)
    w.update_subscriptions([dy, loud], auto=True)
    assert w.notices.count_of(MS.EXPIRY_KEY) == 3 and [b[0] for b in w.balloons] == ["登录"]


def test_login_expiry_is_reported_once_per_platform_before_a_batch(win, fresh_appdata):
    w = win
    now = time.time()
    _cookie_file(fresh_appdata, "douyin", [(".douyin.com", "sessionid", now + 3 * 86400 + 3600),
                                           (".douyin.com", "sessionid_ss", now + 30 * 86400)])
    _cookie_file(fresh_appdata, "bilibili", [(".bilibili.com", "SESSDATA", now - 86400)])
    _cookie_file(fresh_appdata, "weibo", [(".weibo.com", "SUB", now + 60 * 86400)])
    for u in (DY, BL, "https://weibo.com/u/1234567890", IG):
        w.subs.add(u)
    w.balloons.clear()
    w.update_subscriptions(list(w.subs.items))               # a manual update never checks
    assert not any(h[1] == "登录" for h in w.notices.history)
    for x in list(w.sched.tasks.values()):
        w.sched.cancel(x.id)
    assert w.update_subscriptions(list(w.subs.items), auto=True)[0] == 4
    alerts = [h for h in w.notices.history if h[1] == "登录"]
    assert len(alerts) == 1 and alerts[0][3] == "warn"
    text = alerts[0][2]
    assert text.startswith("登录即将过期或已过期：哔哩哔哩 已于 ") and "、抖音 " in text and "（还有 3 天）" in text
    assert "微博" not in text and "Instagram" not in text
    assert w.notices.current == "登录：" + text and w.notices.action_labels == [MS.ACTION_LOGIN]
    assert w.balloons[-1] == ("登录", text) and w._tray_route == MS.TRAY_ROUTE_LOGIN
    # once per platform: the next batch is quiet (v0.12: the history merges a key's notices into one entry, so count
    # the notices behind it, and the balloons)
    n_balloons = len(w.balloons)
    for x in list(w.sched.tasks.values()):
        w.sched.cancel(x.id)
    w.update_subscriptions(list(w.subs.items), auto=True)
    assert len([h for h in w.notices.history if h[1] == "登录"]) == 1
    assert w.notices.count_of(MS.EXPIRY_KEY) == 1 and len(w.balloons) == n_balloons
    # v0.12: once a day - the next day both are reminded again, in one notice and one balloon ...
    for x in list(w.sched.tasks.values()):
        w.sched.cancel(x.id)
    w._clock = lambda: now + 86400 + 60
    w.update_subscriptions(list(w.subs.items), auto=True)
    assert w.notices.count_of(MS.EXPIRY_KEY) == 2 and len(w.balloons) == n_balloons + 1
    assert "哔哩哔哩 已于 " in w.balloons[-1][1] and "抖音 " in w.balloons[-1][1]
    # ... and a login that went from 即将过期 to 已过期 pops at once, alone
    _cookie_file(fresh_appdata, "douyin", [(".douyin.com", "sessionid", now - 60)])
    for x in list(w.sched.tasks.values()):
        w.sched.cancel(x.id)
    w.update_subscriptions(list(w.subs.items), auto=True)
    assert w.notices.count_of(MS.EXPIRY_KEY) == 3 and len(w.balloons) == n_balloons + 2
    assert "抖音 已于 " in w.balloons[-1][1] and "哔哩哔哩" not in w.balloons[-1][1]


def test_held_platform_skips_its_logged_in_subscriptions(win, fresh_appdata):
    w = win
    _cookie_file(fresh_appdata, "douyin", [(".douyin.com", "sessionid", time.time() + 90 * 86400)])
    dy2 = "https://www.douyin.com/user/MS4wLjABAAAAdy2"
    for u in (DY, dy2, BL, TT):
        w.subs.add(u)
    assert login_guard.hold("douyin", "滑块验证", url=DY)
    assert login_guard.hold("bilibili", "验证码")             # held, but its tasks carry no login: not skipped
    added, skipped = w.update_subscriptions(list(w.subs.items), auto=True)
    assert (added, skipped) == (2, 0)
    assert {x.spec.url for x in w.sched.tasks.values()} == {BL, TT}
    held = MS.AUTO_HELD.format(n=2, platforms="抖音")
    assert w.notices.current.startswith("订阅自动更新：已加入 2 个任务") and w.notices.current.endswith(held)
    for x in list(w.sched.tasks.values()):
        _end(w, x, DONE, ok=1)
    assert w.notices.current == MS.AUTO_DONE.format(subs=4, files=2) + held
    # a manual update is not filtered here (the scheduler's hold decides)
    assert w.update_subscriptions([w.subs.find(DY)]) == (1, 0)
    # every subscription of the batch held: no task, one plain notice, no balloon
    w.balloons.clear()
    assert w.update_subscriptions([w.subs.find(dy2)], auto=True) == (0, 0)
    assert "没有加入任务" in w.notices.current and w.balloons == []
    login_guard.release("douyin")
    login_guard.release("bilibili")


def test_partial_runs_keep_the_failure_streak(win):
    w = win
    st = _subscribe_and_add(w, IG)[IG]
    sub = w.subs.find(IG)
    _end(w, st, FAILED, kind="transient", message="timeout")
    _end(w, st, QUEUED)
    _end(w, st, FAILED, kind="transient", message="timeout")
    assert sub.fail_streak == 2
    _end(w, st, QUEUED)
    _end(w, st, DONE, ok=5, fail=2)
    assert (sub.outcome, sub.fail_streak, sub.last_new, sub.last_ok) == ("partial", 2, 5, False)
    assert sub.last_error_kind == "partial" and sub.last_error == MS.PARTIAL_FILES.format(fail=2, ok=5)
    _end(w, st, QUEUED)
    _end(w, st, DONE, ok=1, kind="need_login")              # login ran out half-way (contract ④)
    assert (sub.outcome, sub.fail_streak, sub.last_error_kind) == ("partial", 2, "need_login")
    assert sub.last_error == MS.PARTIAL_LOGIN.format(ok=1)
    dlg = w._open_subscriptions()
    row = dlg.row_of(sub)
    assert dlg.table.item(row, sd.COL_NEW).text() == "1 个文件（需要登录）"
    assert dlg.table.item(row, sd.COL_ERROR).text().startswith("需要登录：下载中途需要登录")
    dlg.cb_failed.setChecked(True)
    assert [s.url for s in dlg.visible_subscriptions()] == [IG]
    _end(w, st, QUEUED)
    _end(w, st, DONE, ok=0, kind="need_verify")
    assert (sub.outcome, sub.last_error_kind) == ("partial", "need_verify")
    _end(w, st, QUEUED)
    _end(w, st, NEED_VERIFY, message="需要验证")              # nothing saved: a real failure
    assert (sub.outcome, sub.fail_streak, sub.last_error_kind) == ("failed", 3, "need_verify")
    _end(w, st, QUEUED)
    _end(w, st, DONE, ok=2)
    assert (sub.outcome, sub.fail_streak, sub.last_error_kind, sub.last_new) == ("ok", 0, "", 2)
    assert dlg.table.item(dlg.row_of(sub), sd.COL_NEW).text() == "2 个文件"
    dlg.close()
    QApplication.processEvents()


def test_record_run_partial_semantics(og_tmp):
    store = SubscriptionStore(og_tmp / "subs.json")
    sub, _ = store.add(IG)
    store.record_run(IG, 0, 1.0, ok=False, error_kind="transient", error="x")
    store.record_run(IG, 4, 2.0, error_kind="need_login", error="half", partial=True)
    assert (sub.outcome, sub.fail_streak, sub.last_new, sub.last_error_kind, sub.last_ok) == \
        ("partial", 1, 4, "need_login", False)
    back = SubscriptionStore.load(store.path).find(IG)
    assert back.outcome == "partial" and back.last_outcome == "partial"
    store.record_run(IG, 1, 3.0)
    assert (sub.outcome, sub.fail_streak) == ("ok", 0)
    old = Subscription.from_dict({"url": IG, "platform": "instagram", "ident": "nasa", "last_run": 5.0,
                                  "last_ok": False})
    assert old.outcome == "failed" and Subscription(url=IG, platform="instagram", ident="nasa").outcome == "never"


def test_works_page_replaces_a_tab_subscription_from_v010(og_tmp):
    """v0.10 accepted 「喜欢」 list links; their key is the works page's, so adding the works page used to report 「已在
    列表中」 while every update of the stored link failed with 暂不支持.  Now the stale one becomes the works page."""
    store = SubscriptionStore(og_tmp / "subs.json")
    tab = "https://www.douyin.com/user/MS4wLjABAAAAlikes?showTab=like"
    works = "https://www.douyin.com/user/MS4wLjABAAAAlikes"
    stale = Subscription(url=tab, platform="douyin", ident="MS4wLjABAAAAlikes", name="某作者", kind="profile",
                         max_items=30)
    store.items.append(stale)
    store.save()
    assert SUBS.subscribe_problem(tab) and sub_key(tab) == sub_key(works)
    sub, created = store.add(works)
    assert sub is stale and created and len(store.items) == 1
    assert sub.url == router.classify(works).url and not SUBS.subscribe_problem(sub.url)
    assert (sub.name, sub.max_items) == ("某作者", 30)
    assert SubscriptionStore.load(store.path).find(works).url == sub.url
    assert store.add(works) == (sub, False)


def test_converted_tab_subscription_starts_with_a_clean_run_record(og_tmp):
    """The failures of the old 「喜欢」 list (「暂不支持」 on every update) do not follow the works page: no automatic
    back-off for hours, not shown as failed right after the user did what README says."""
    store = SubscriptionStore(og_tmp / "subs.json")
    tab = "https://www.douyin.com/user/MS4wLjABAAAAlikes?showTab=like"
    works = "https://www.douyin.com/user/MS4wLjABAAAAlikes"
    store.items.append(Subscription(url=tab, platform="douyin", ident="MS4wLjABAAAAlikes", name="某作者",
                                    kind="profile", added=1_700_000_000.0))
    t0 = time.time() - 60
    for i in range(4):
        store.record_run(tab, 0, t0 + i, ok=False, error_kind="unsupported", error="暂不支持下载「喜欢」列表")
    old = store.find(tab)
    assert old.fail_streak == 4 and SUBS.sub_backoff_active(old)
    sub, created = store.add(works)
    assert created and sub is old and sub.url == router.classify(works).url
    assert (sub.fail_streak, sub.last_ok, sub.last_error_kind, sub.last_error) == (0, True, "", "")
    assert sub.last_outcome == ""
    assert store.backoff_seconds(sub) == 0 and not SUBS.sub_backoff_active(sub)
    assert sub.outcome == "never" and sub.added == 1_700_000_000.0 and sub.name == "某作者"
    assert SubscriptionStore.load(store.path).find(works).fail_streak == 0


def test_partial_run_with_failed_files_lifts_the_back_off(og_tmp):
    """Three failures put a subscription into the automatic back-off; a run that downloads again but keeps one failing
    file (「部分失败」) ends it -- the streak stays for 只看失败 -- while a half-way login problem keeps it."""
    store = SubscriptionStore(og_tmp / "subs.json")
    sub, _ = store.add(IG)
    t0 = 1_800_000_000.0
    for i in range(3):
        store.record_run(IG, 0, t0 + i, ok=False, error_kind="transient", error="HTTP 412")
    assert SUBS.backoff_seconds(sub) == 4800.0 and SUBS.sub_backoff_active(sub, t0 + 3600)
    store.record_run(IG, 5, t0 + 3600, error_kind="partial", error="1 个文件下载失败", partial=True)
    assert sub.fail_streak == 3 and not sub.last_ok and sub.last_outcome == "partial"
    assert SUBS.backoff_seconds(sub) == 0.0 and not SUBS.sub_backoff_active(sub, t0 + 3700)
    store.record_run(IG, 1, t0 + 3800, error_kind="need_login", error="中途需要登录", partial=True)
    assert SUBS.backoff_seconds(sub) == 4800.0 and SUBS.sub_backoff_active(sub, t0 + 3900)


# ====================================================================== v0.12: B站 lists of one UP主 (e8)
UP = "528182630"
BILI_LISTS = [f"https://space.bilibili.com/{UP}/lists/111111?type=season",
              f"https://space.bilibili.com/{UP}/lists/222222?type=season",
              f"https://space.bilibili.com/{UP}/channel/seriesdetail?sid=333333",
              f"https://space.bilibili.com/{UP}/favlist?fid=444444"]
BILI_OLD_KEY = f"bilibili:collection:{UP}"


def _media(root: Path, platform: str, author: str, work: str) -> Path:
    p = root / platform / author / f"20260101_{work}_1.jpg"
    p.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(32, 24, QImage.Format_RGB32)
    img.fill(QColor("#2266aa"))
    assert img.save(str(p), "JPG")
    return p


def test_bili_lists_of_one_up_are_separate_subscriptions(og_tmp):
    store = SubscriptionStore(og_tmp / "subs.json")
    made = [store.add(u) for u in BILI_LISTS]
    assert [created for _, created in made] == [True] * 4, "v0.11: 1 subscription + 3 「已在列表中」"
    assert len({s.key for s in store.items}) == 4 and {s.ident for s in store.items} == {UP}
    assert all(SUBS.legacy_key(s.url) == BILI_OLD_KEY != s.key for s in store.items)
    # the same list through its 播放全部 link is the same subscription
    same = f"https://www.bilibili.com/medialist/play/{UP}?business=space_collection&business_id=111111"
    assert store.add(same) == (made[0][0], False)
    # 抖音 collections were separate already
    for u in ("https://www.douyin.com/collection/7300000000000000001",
              "https://www.douyin.com/collection/7300000000000000002"):
        assert store.add(u)[1]
    assert len(SubscriptionStore.load(store.path)) == 6


def test_bili_lists_keep_their_own_queue_runs_caps_and_new_counts(win):
    w = win
    subs = [w.subs.add(u)[0] for u in BILI_LISTS]
    w.subs.set_override([subs[1].key], None, None, 360)
    assert w.update_subscriptions(subs, auto=True) == (4, 0), "find_active does not merge two lists of the UP主"
    tasks = {t.spec.url: t for t in w.sched.tasks.values()}
    assert len(tasks) == 4
    assert w.sched.find_active(subs[0].url) is tasks[subs[0].url]
    # the 画质上限 of each list's own subscription
    assert w._max_height_for_spec(tasks[subs[1].url].spec) == 360
    assert w._max_height_for_spec(tasks[subs[0].url].spec) == w.s.max_height_for("bilibili")
    # 「新」 sources: each list's own key
    root = Path(w.s.out_dir)
    w._on_file_saved(tasks[subs[0].url], "ok", str(_media(root, "bilibili", "某UP", "BV1a")))
    w._on_file_saved(tasks[subs[0].url], "ok", str(_media(root, "bilibili", "某UP", "BV1b")))
    w._on_file_saved(tasks[subs[2].url], "ok", str(_media(root, "bilibili", "某UP", "BV2a")))
    assert pump(lambda: w._indexer.processed >= 3, 10)
    assert w.library.new_counts() == {subs[0].key: 2, subs[2].key: 1}
    # run records: each list only its own
    _end(w, tasks[subs[0].url], FAILED, kind="rate_limited", message="412")
    _end(w, tasks[subs[2].url], DONE, ok=1)
    assert (subs[0].fail_streak, subs[1].fail_streak, subs[2].last_new, subs[3].last_run) == (1, 0, 1, 0.0)
    dlg = w._open_subscriptions()
    assert [dlg.unseen_of(s) for s in subs] == [2, 0, 1, 0]
    dlg.close()
    QApplication.processEvents()


def test_bili_new_sources_move_to_the_new_keys_once(og_tmp):
    root = og_tmp / "dl"
    lib = Library(og_tmp / "library.db")
    try:
        for i in range(3):
            lib.add_file(_media(root, "bilibili", "某UP", f"BV{i}"), root=root, new=True, src=BILI_OLD_KEY)
        lib.add_file(_media(root, "x", "nasa", "777"), root=root, new=True, src="x:profile:nasa")
        f = og_tmp / "subs.json"
        old = {"url": BILI_LISTS[0], "platform": "bilibili", "ident": UP, "kind": "collection",
               "name": "某UP / 合集_歌", "name_auto": True}
        f.write_text(json.dumps([old, {"url": IG, "platform": "instagram", "ident": "nasa", "name": "NASA"}]),
                     "utf-8")
        store = SubscriptionStore.load(f)
        sub = store.items[0]
        assert sub.key_version == 0 and sub.key != BILI_OLD_KEY
        assert SUBS.migrate_legacy_keys(store, None) == [] and store.items[0].key_version == 0, "no library: later"
        moved = SUBS.migrate_legacy_keys(store, lib.rename_src)
        assert moved == [(BILI_OLD_KEY, sub.key, 3)]
        assert lib.new_counts() == {sub.key: 3, "x:profile:nasa": 1}, "「新 N」 unchanged, under the new key"
        assert [s.key_version for s in SubscriptionStore.load(f).items] == [SUBS.KEY_VERSION] * 2
        assert SUBS.migrate_legacy_keys(SubscriptionStore.load(f), lib.rename_src) == [], "once"
        # ambiguous: two lists of the UP主 (a hand-edited v0.11 file), or a list link without an id that owns the
        # old key - nothing moves, both are marked
        for extra in (BILI_LISTS[1], f"https://space.bilibili.com/{UP}/favlist"):
            lib.rename_src(sub.key, BILI_OLD_KEY)
            f.write_text(json.dumps([old, {"url": extra, "platform": "bilibili", "ident": UP,
                                           "kind": "collection"}]), "utf-8")
            st2 = SubscriptionStore.load(f)
            assert len(st2) == 2 and SUBS.migrate_legacy_keys(st2, lib.rename_src) == []
            assert lib.new_counts()[BILI_OLD_KEY] == 3 and all(s.key_version == SUBS.KEY_VERSION for s in st2.items)
        # a library that fails: not marked, the next start tries again
        f.write_text(json.dumps([old]), "utf-8")
        st3 = SubscriptionStore.load(f)

        def boom(a, b):
            raise RuntimeError("database is locked")

        assert SUBS.migrate_legacy_keys(st3, boom) == [] and st3.items[0].key_version == 0
        assert SUBS.migrate_legacy_keys(st3, lib.rename_src) == [(BILI_OLD_KEY, st3.items[0].key, 3)]
    finally:
        lib.close()


def test_the_window_moves_old_bili_new_sources_at_start(app, fresh_appdata, og_tmp):
    root = og_tmp / "dl"
    lib = Library(library_file())
    try:
        for i in range(2):
            lib.add_file(_media(root, "bilibili", "某UP", f"BV{i}"), root=root, new=True, src=BILI_OLD_KEY)
    finally:
        lib.close()
    subscriptions_file().write_text(json.dumps([{"url": BILI_LISTS[3], "platform": "bilibili", "ident": UP,
                                                 "kind": "collection", "name": "收藏"}]), "utf-8")
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(root), False, False
    w = MainWindow(s)
    try:
        sub = w.subs.items[0]
        assert sub.key == f"{BILI_OLD_KEY}:fav:444444" and sub.key_version == SUBS.KEY_VERSION
        assert w.library.new_counts() == {sub.key: 2} and w._sub_new_counts() == {sub.key: 2}
        saved = json.loads(subscriptions_file().read_text("utf-8"))
        assert saved[0]["key_version"] == SUBS.KEY_VERSION
    finally:
        w._health_timer.stop()
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()


# ====================================================================== v0.12: 修改链接…
XHS_OLD = "https://www.xiaohongshu.com/user/profile/5f3c1a2b0000000001001234?xsec_token=OLD"
XHS_NEW = "https://www.xiaohongshu.com/user/profile/5f3c1a2b0000000001001234?xsec_token=NEW&xsec_source=pc_share"


def test_store_relink_rules(og_tmp):
    store = SubscriptionStore(og_tmp / "subs.json")
    xhs, _ = store.add(XHS_OLD, "小红书作者")
    x, _ = store.add("https://x.com/oldname")
    named, _ = store.add("https://x.com/someone", "我起的名字")
    store.add(TT)
    key = xhs.key
    assert store.relink(xhs, XHS_NEW) == (key, "") and xhs.key == key and xhs.url == router.classify(XHS_NEW).url
    assert xhs.name == "小红书作者"
    # another @name: the id follows, the default name (the old @name) too, a typed name stays
    assert store.relink(x, "https://x.com/NewName") == ("x:profile:oldname", "")
    assert (x.ident, x.name, x.key) == ("NewName", "NewName", "x:profile:newname")
    store.relink(named, "https://x.com/renamed")
    assert named.name == "我起的名字"
    # refused, nothing changed
    assert store.relink(x, TT)[1] == SUBS.WHY_RELINK_PLATFORM
    assert store.relink(x, "https://x.com/nasa/status/1")[1] == SUBS.WHY_SINGLE
    assert store.relink(x, "https://x.com/renamed")[1] == SUBS.WHY_RELINK_TAKEN.format(name="我起的名字")
    bl, _ = store.add("https://space.bilibili.com/12345")
    assert store.relink(bl, BILI_LISTS[0])[1] == SUBS.WHY_RELINK_KIND
    assert store.relink(Subscription(url=IG, platform="instagram", ident="nasa"), IG)[1] == SUBS.WHY_RELINK_GONE
    assert x.url == "https://x.com/NewName"
    loaded = {s.key: s for s in SubscriptionStore.load(store.path).items}
    assert loaded["x:profile:newname"].name == "NewName" and loaded[key].url == router.classify(XHS_NEW).url


def test_relink_same_account_replaces_only_the_link(win):
    w = win
    sub, _ = w.subs.add(XHS_OLD, "小红书作者")
    w.subs.set_override([sub.key], True, False, 720)
    w.subs.record_run(XHS_OLD, 5, 1000.0)
    key = sub.key
    assert w._relink_subscription(sub, XHS_NEW) == MS.RELINK_SAME.format(name="小红书作者")
    assert sub.key == key and sub.url == router.classify(XHS_NEW).url and len(w.subs) == 1
    assert (sub.name, sub.images, sub.videos, sub.max_height, sub.last_new, sub.last_run) == \
        ("小红书作者", True, False, 720, 5, 1000.0)


def test_relink_renamed_account_moves_records_new_and_offers_the_folder(win, monkeypatch):
    w = win
    sub, _ = w.subs.add("https://x.com/oldname")
    w.subs.set_override([sub.key], None, True, 480)
    for i in range(2):
        w.subs.record_run(sub.url, 0, 1000.0 + i, ok=False, error_kind="transient", error="timeout")
    old_key = sub.key
    root = Path(w.s.out_dir)
    for i in range(2):
        w.library.add_file(_media(root, "x", "oldname", f"1{i}"), root=root, new=True, src=old_key)
    asked: list = []
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: asked.append(title) or True)
    calls: list = []
    roots: list = []

    def rename(lib, old_dir, new_dir, running=None, root=None):
        calls.append((lib, old_dir, new_dir, running()))
        roots.append(root)
        return True, ""

    monkeypatch.setattr(relocate, "rename_folder", rename)
    msg = w._relink_subscription(sub, "https://x.com/NewName")
    assert asked == ["修改链接", "文件夹改名"]
    assert (sub.ident, sub.name, sub.key) == ("NewName", "NewName", "x:profile:newname")
    assert (sub.videos, sub.max_height, sub.fail_streak, sub.last_run) == (True, 480, 2, 1001.0)
    assert w.library.new_counts() == {sub.key: 2}
    assert calls == [(w.library, os.path.join(w.s.out_dir, "x", "oldname"), os.path.join(w.s.out_dir, "x", "NewName"),
                      [])]
    assert roots == [w.s.out_dir], "v0.17: the rename is told the download dir"
    assert msg == "；".join([MS.RELINK_MOVED.format(name="NewName"), MS.RELINK_NEW_MOVED.format(n=2),
                            MS.FOLDER_RENAMED.format(new="NewName")])


@pytest.mark.parametrize("result, expect", [
    ((False, relocate.RENAME_NOT_READY), "文件夹没有改名：文件夹改名功能尚未完成"),
    ((False, "同平台还有任务正在运行，请等它结束"), "文件夹没有改名：同平台还有任务正在运行，请等它结束"),
    (RuntimeError("boom"), "文件夹没有改名：RuntimeError: boom"),
])
def test_relink_shows_why_the_folder_was_not_renamed(win, monkeypatch, result, expect):
    w = win
    sub, _ = w.subs.add("https://www.tiktok.com/@oldname")
    (Path(w.s.out_dir) / "tiktok" / "oldname").mkdir(parents=True)
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: True)

    def rename(lib, old_dir, new_dir, running=None, root=None):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(relocate, "rename_folder", rename)
    msg = w._relink_subscription(sub, "https://www.tiktok.com/@newname")
    assert sub.key == "tiktok:profile:newname" and expect in msg, msg
    # (review) the way out is the library's own 「文件夹改名…」 (it keeps 收藏 / 标签), not Explorer
    assert "「已下载内容」" in msg and "资源管理器" not in msg
    assert "「文件夹改名…」把「oldname」改名为「newname」" in msg
    assert (Path(w.s.out_dir) / "tiktok" / "oldname").is_dir(), "nothing moved by the window itself"


def test_relink_shows_the_rename_message_and_names_a_list_change(win, monkeypatch):
    """(review) A done rename shows rename_folder's own message (how many library posts followed); another list of the
    same UP主 is not called 「账号改名」."""
    w = win
    sub, _ = w.subs.add("https://www.threads.com/@oldname")
    (Path(w.s.out_dir) / "threads" / "oldname").mkdir(parents=True)
    done = "已把文件夹「oldname」改名为「newname」，资料库里 3 个作品跟着改好了"
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: True)
    monkeypatch.setattr(relocate, "rename_folder", lambda lib, old_dir, new_dir, running=None, root=None: (True, done))
    assert w._relink_subscription(sub, "https://www.threads.com/@newname").endswith("；" + done)
    asked: list = []
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: asked.append(text) or True)
    bl, _ = w.subs.add(BILI_LISTS[0])
    msg = w._relink_subscription(bl, BILI_LISTS[1])
    assert asked == [MS.RELINK_ASK_LIST] and msg == MS.RELINK_MOVED_LIST.format(name=UP)
    assert bl.key == SUBS.sub_key(BILI_LISTS[1]) and bl.ident == UP


def test_relink_can_be_declined_and_waits_for_running_tasks(win, monkeypatch):
    w = win
    sub, _ = w.subs.add("https://www.instagram.com/oldname/")
    (Path(w.s.out_dir) / "instagram" / "oldname").mkdir(parents=True)
    answers = [False]
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: answers.pop(0))
    monkeypatch.setattr(relocate, "rename_folder", lambda *a, **k: pytest.fail("never asked for"))
    assert w._relink_subscription(sub, "https://www.instagram.com/newname/") == MS.RELINK_CANCELLED
    assert sub.key == "instagram:profile:oldname"
    answers[:] = [True, False]                              # yes to the link, no to the folder
    msg = w._relink_subscription(sub, "https://www.instagram.com/newname/")
    assert sub.key == "instagram:profile:newname" and msg.endswith(MS.FOLDER_KEPT.format(old="oldname"))
    # a task of the subscription is still queued: refused
    w.update_subscriptions([sub])
    assert w._relink_subscription(sub, "https://www.instagram.com/third/") == MS.RELINK_BUSY.format(name="newname")
    assert sub.key == "instagram:profile:newname"
    # (no old folder, or the new one exists already: no question)
    for t in list(w.sched.tasks.values()):
        w.sched.cancel(t.id)
    answers[:] = [True]
    assert w._relink_subscription(sub, "https://www.instagram.com/third/") == MS.RELINK_MOVED.format(name="third")


def test_relink_from_the_window_resolves_a_short_link(win, monkeypatch):
    w = win
    calls: list = []

    def resolve(url, proxy=None, timeout=15):
        calls.append(url)
        return XHS_NEW

    monkeypatch.setattr(router, "resolve_short", resolve)
    sub, _ = w.subs.add(XHS_OLD, "小红书作者")
    dlg = w._open_subscriptions()
    m = dlg.context_menu_for([sub])
    texts = [a.text() for a in m.actions()]
    assert sd.RELINK_ACTION in texts and sd.PAUSE_ACTION in texts and sd.NOTIFY_ACTION in texts
    assert sd.INTERVAL_MENU in texts and sd.RESUME_ACTION not in texts
    m.deleteLater()
    assert dlg.relink_to(sub, "复制这段打开小红书 https://xhslink.com/a/AbCd 看看") is False
    assert pump(lambda: dlg.relinking == 0 and not dlg.status.text().startswith("修改链接：正在"))
    assert calls == ["https://xhslink.com/a/AbCd"]
    assert sub.url == router.classify(XHS_NEW).url and dlg.status.text() == MS.RELINK_SAME.format(name="小红书作者")
    assert dlg.table.item(dlg.row_of(sub), sd.COL_URL).text() == sub.url
    assert dlg.relink_to(sub, "没有链接") is False and dlg.status.text() == "修改链接：没有识别到链接"
    assert dlg.relink_to(sub, TT) is True and dlg.status.text() == SUBS.WHY_RELINK_PLATFORM
    dlg.close()
    QApplication.processEvents()


# ====================================================================== v0.12: pause / interval / notify in the window
def test_window_pause_interval_notify_and_the_paused_filter(win):
    w = win
    ig, _ = w.subs.add(IG, "NASA")
    tt, _ = w.subs.add(TT, "scout")
    w.s.sub_auto_hours = 6
    dlg = w._open_subscriptions()
    heads = [dlg.table.horizontalHeaderItem(c).text() for c in range(dlg.table.columnCount())]
    assert heads[sd.COL_NEXT] == "下次检查" and heads[-1] == "链接"
    m = dlg.context_menu_for([ig])
    next(a for a in m.actions() if a.text() == sd.PAUSE_ACTION).trigger()
    m.deleteLater()
    assert ig.paused and not tt.paused and "已暂停 1 个订阅" in dlg.status.text()
    assert dlg.table.item(dlg.row_of(ig), sd.COL_NEXT).text() == "已暂停"
    dlg.cb_paused.setChecked(True)
    assert [s.name for s in dlg.visible_subscriptions()] == ["NASA"] and dlg.status.text() == "已暂停的订阅：1 / 2"
    dlg.cb_paused.setChecked(False)
    m = dlg.context_menu_for([ig, tt])
    labels = [a.text() for a in m.actions()]
    assert sd.PAUSE_ACTION in labels and sd.RESUME_ACTION in labels and sd.RELINK_ACTION not in labels
    interval = next(a for a in m.actions() if a.text() == sd.INTERVAL_MENU).menu()
    assert [a.text() for a in interval.actions()] == ["跟随全局", "每 1 小时", "每 3 小时", "每 6 小时", "每 12 小时",
                                                      "每天", "自定义…"]
    next(a for a in interval.actions() if a.text() == "每天").trigger()
    m.deleteLater()
    assert ig.interval_hours == tt.interval_hours == 24
    assert "检查周期：每天" in dlg.table.item(dlg.row_of(tt), sd.COL_NEXT).toolTip()
    m = dlg.context_menu_for([tt])
    notify = next(a for a in m.actions() if a.text() == sd.NOTIFY_ACTION)
    assert notify.isCheckable() and notify.isChecked()
    notify.trigger()
    m.deleteLater()
    assert not tt.notify and dlg.table.item(dlg.row_of(tt), sd.COL_NEXT).text().endswith(" · 不通知")
    m = dlg.context_menu_for([ig])
    next(a for a in m.actions() if a.text() == sd.RESUME_ACTION).trigger()
    m.deleteLater()
    assert not ig.paused and dlg.status.text() == "已恢复 1 个订阅"
    saved = {d["url"]: d for d in json.loads(subscriptions_file().read_text("utf-8"))}
    assert (saved[IG]["paused"], saved[IG]["interval_hours"], saved[TT]["notify"]) == (False, 24, False)
    dlg.close()
    QApplication.processEvents()
    w.s.sub_auto_hours = 0


def test_window_fits_a_narrow_screen(win, monkeypatch):
    """(review) 下次检查 made the window 100 px wider: on a screen 1280 px wide (1920 at 150 %) it is narrowed to
    fit, never below the v0.11 width."""
    from PySide6.QtCore import QRect

    class Screen:
        def __init__(self, width: int):
            self.width = width

        def availableGeometry(self):
            return QRect(0, 0, self.width, 1000)

    for width, expect in ((1920, sd.DEFAULT_SIZE[0]), (1366, 1326), (1280, 1240), (800, sd.MIN_DEFAULT_WIDTH)):
        screen = Screen(width)
        monkeypatch.setattr(sd.SubscriptionsDialog, "screen", lambda self, s=screen: s)
        dlg = sd.SubscriptionsDialog(win.subs, win.update_subscriptions, win)
        assert (dlg.width(), dlg.height()) == (expect, sd.DEFAULT_SIZE[1]), width
        dlg.deleteLater()
    assert sd.MIN_DEFAULT_WIDTH <= 1280 - 40


def test_a_long_status_never_widens_the_window(win):
    """(final review ux-4) A 修改链接 result of several sentences made the window 2400 px wide (the status line sat in
    the button row unelided), and it never shrank back: the status is elided to its room, its full text stays
    ``text()`` and the tooltip."""
    from PySide6.QtWidgets import QLabel

    dlg = win._open_subscriptions()
    dlg.resize(1240, 560)
    QApplication.processEvents()
    busy = "有X / Twitter的下载任务正在运行（还不知道它会保存到哪个文件夹），请等它结束后再改名"
    long = "；".join([MS.RELINK_MOVED.format(name="NASA"), MS.RELINK_NEW_MOVED.format(n=12),
                     MS.FOLDER_NOT_RENAMED.format(msg=busy, old="OldName", new="NewName")])
    dlg.status.setText(long)
    QApplication.processEvents()
    assert dlg.width() == 1240 and dlg.minimumSizeHint().width() <= 1240
    assert dlg.status.text() == long and QLabel.text(dlg.status).endswith("…") and dlg.status.toolTip() == long
    dlg.status.setText("已恢复 1 个订阅")
    QApplication.processEvents()
    assert dlg.width() == 1240 and QLabel.text(dlg.status) == "已恢复 1 个订阅" and dlg.status.toolTip() == ""
    # (final review ui-9) a caller's own tooltip (修改链接's result, the refused links) belongs to that text only: a
    # later text that is cut shows itself in the tooltip, not the old message
    dlg.status.setText("修改链接：已换成新账号的链接")
    dlg.status.setToolTip("「我关注的摄影师」已换成新账号的链接：…")
    assert dlg.status.toolTip() == "「我关注的摄影师」已换成新账号的链接：…"
    dlg.status.setText(long)
    QApplication.processEvents()
    assert QLabel.text(dlg.status).endswith("…") and dlg.status.toolTip() == long
    dlg.close()
    QApplication.processEvents()


def test_next_check_fits_its_column_sorts_by_time_and_follows_the_settings(win, monkeypatch):
    """(final review ux-9 / ux-8) 下次检查 fits 「11-05 17:04 · 不通知」 in the app font; it sorts by the time (a date
    two days away came before tonight, 即将 last); the open window follows 设置 → 订阅自动更新间隔 0 and the minute
    tick (it kept showing the old times)."""
    from PySide6.QtGui import QFont, QFontDatabase, QFontInfo, QFontMetrics

    yahei = Path(os.environ.get("WINDIR") or "C:\\Windows") / "Fonts" / "msyh.ttc"
    # (the offscreen platform does not load it by itself; removed again: other tests keep their fonts)
    fid = QFontDatabase.addApplicationFont(str(yahei)) if yahei.is_file() else -1
    try:
        f = QFont("Microsoft YaHei UI")
        f.setPointSizeF(9.5)
        if QFontInfo(f).family() == "Microsoft YaHei UI":       # (the app font, gui.app.run_gui)
            for col, text in ((sd.COL_NEXT, "11-05 17:04 · 不通知"), (sd.COL_NEXT, "不自动更新 · 不通知"),
                              (sd.COL_ADDED, "2026-09-24 19:00"), (sd.COL_LAST_RUN, "2026-11-03 16:44")):
                assert QFontMetrics(f).horizontalAdvance(text) + 2 * 3 <= sd.COLUMN_WIDTHS[col], text
    finally:
        if fid >= 0:
            QFontDatabase.removeApplicationFont(fid)
    w = win
    now = time.mktime(time.localtime()[:3] + (12, 0, 0, 0, 0, -1))
    w._clock = lambda: now
    w.s.sub_auto_hours = 6
    w.s.sub_last_auto_run = now
    subs = {}
    for name, url, hours, ago in (("tonight", IG, 6, 0.5), ("later", TT, 48, 0.0),
                                  ("due", "https://www.threads.com/@zuck", 1, 2.0)):
        sub, _ = w.subs.add(url, name)
        sub.interval_hours, sub.last_check = hours, now - ago * 3600
        subs[name] = sub
    paused, _ = w.subs.add("https://x.com/nasa", "paused")
    paused.paused = True
    dlg = w._open_subscriptions()
    dlg.table.sortItems(sd.COL_NEXT, Qt.AscendingOrder)
    order = [dlg.table.item(r, sd.COL_NAME).text() for r in range(dlg.table.rowCount())]
    assert order == ["due", "tonight", "later", "paused"], order
    assert dlg.table.item(dlg.row_of(subs["due"]), sd.COL_NEXT).text() == "即将"
    # 设置 → 订阅自动更新间隔 = 0 (the post-accept path of 设置 OK), the window stays open
    from cozone.gui import mw_dialogs

    class _Sig:
        def connect(self, *_a, **_k):
            return None

    class _Dlg:
        motion_preferences_changed = _Sig()

        def __init__(self, settings, parent=None):
            self.s = settings

        def exec(self):
            self.s.sub_auto_hours = 0
            return 1

        def deleteLater(self):
            pass
    monkeypatch.setattr(mw_dialogs, "SettingsDialog", _Dlg)
    w._open_settings()
    cells = {dlg.table.item(r, sd.COL_NAME).text(): dlg.table.item(r, sd.COL_NEXT).text()
             for r in range(dlg.table.rowCount())}
    assert cells == {"due": "不自动更新", "tonight": "不自动更新", "later": "不自动更新", "paused": "已暂停"}, cells
    # ... and the minute tick
    w.s.sub_auto_hours = 6
    assert w._auto_update_tick(now) is True                     # (「due」 is due: queued at once)
    assert dlg.table.item(dlg.row_of(subs["due"]), sd.COL_NEXT).text() == "13:00"
    dlg.close()
    QApplication.processEvents()
    w.s.sub_auto_hours = 0


def test_new_fields_round_trip_and_old_files_load(og_tmp):
    f = og_tmp / "subs.json"
    old = {"url": IG, "platform": "instagram", "ident": "nasa", "name": "NASA", "kind": "profile"}
    f.write_text(json.dumps([old]), "utf-8")
    s = SubscriptionStore.load(f).items[0]
    assert (s.paused, s.interval_hours, s.notify, s.last_check, s.alert_kind, s.local_at, s.key_version) == \
        (False, 0, True, 0.0, "", 0.0, 0)
    junk = dict(old, paused="yes", interval_hours=999, notify=None, last_check="x", alert_kind=None, alert_at=-5,
                local_at=float("nan"), local_error=7, key_version="2")
    s2 = Subscription.from_dict(junk)
    assert (s2.paused, s2.interval_hours, s2.notify, s2.last_check, s2.alert_kind, s2.alert_at, s2.local_at,
            s2.local_error, s2.key_version) == (False, 0, True, 0.0, "", 0.0, 0.0, "7", 2)
    s3 = Subscription.from_dict(dict(old, paused=True, interval_hours=24, notify=False, last_run=float("inf")))
    assert (s3.paused, s3.interval_hours, s3.interval_text, s3.notify, s3.last_run) == (True, 24, "每天", False, 0.0)
    store = SubscriptionStore(f)
    store.items = [s3]
    store.save()
    back = SubscriptionStore.load(f).items[0]
    assert (back.paused, back.interval_hours, back.notify) == (True, 24, False)
    assert [SUBS.interval_text(h) for h in (0, 1, 6, 24, 48)] == ["跟随全局", "每 1 小时", "每 6 小时", "每天",
                                                                    "每 48 小时"]


def test_subscription_tasks_carry_the_automatic_name_as_folder_hint(win):
    w = win
    dy, _ = w.subs.add(DY)
    w.subs.backfill_name(DY, "小明")                              # filled in from the author folder
    typed, _ = w.subs.add(TT, "我起的名字")
    col, _ = w.subs.add("https://space.bilibili.com/777/favlist?fid=99")
    w.subs.backfill_name(col.url, "某UP主 / 收藏_好歌")
    assert dy.name_auto and col.name_auto and not typed.name_auto
    w.update_subscriptions([dy, typed, col])
    hints = {t.spec.url: t.spec.folder_hint for t in w.sched.tasks.values()}
    assert hints == {dy.url: "小明", typed.url: "", col.url: "某UP主 / 收藏_好歌"}
    back = TaskSpec.from_json(next(t for t in w.sched.tasks.values() if t.spec.url == dy.url).spec.to_json())
    assert back.folder_hint == "小明"


def test_the_login_pause_record_is_saved_only_while_it_is_set(og_tmp):
    """v0.13 小号把关: ``login_paused`` (「先暂停这些订阅」) goes into subscriptions.json only while it is set, a file
    that never used it keeps the v0.12 keys; 恢复 by hand ends it, so 「恢复登录前暂停的订阅」 never brings it back."""
    f = og_tmp / "subs.json"
    store = SubscriptionStore(f)
    a, _ = store.add(DY)
    b, _ = store.add(TT)
    assert all("login_paused" not in d for d in json.loads(f.read_text("utf-8")))
    a.paused, a.login_paused = True, 1_800_000_000.0
    store.save()
    saved = {d["url"]: d for d in json.loads(f.read_text("utf-8"))}
    assert saved[a.url]["login_paused"] == 1_800_000_000.0 and "login_paused" not in saved[b.url]
    back = SubscriptionStore.load(f)
    assert back.find(DY).login_paused == 1_800_000_000.0 and back.find(DY).paused
    assert back.set_paused([back.find(DY).key], False) == 1 and back.find(DY).login_paused == 0.0
    assert all("login_paused" not in d for d in json.loads(f.read_text("utf-8")))
    # a hand-edited file: a record on a subscription that is not paused means nothing; junk is no record
    junk = dict(saved[a.url], paused=False, login_paused=5.0)
    assert Subscription.from_dict(junk).login_paused == 0.0
    assert Subscription.from_dict(dict(saved[a.url], login_paused="x")).login_paused == 0.0

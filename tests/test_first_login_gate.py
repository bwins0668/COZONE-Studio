"""v0.13 G4: 小号把关 - the first login of 抖音 / 小红书 on an offscreen MainWindow (port of the planning scout's
plan013_realdevice/armed_subs.py; temporary APPDATA, test-only fake cookies, no network, no QtWebEngine).

Three 抖音 and two 小红书 subscriptions; two 抖音 author folders carry the anonymous limit's ``cap`` marker (written by
the real ``common.finish_listing``) and one 小红书 subscription's last run needed a login; their update tasks are
queued, next to a pasted 抖音 profile and a pasted single 抖音 video.  The scheduler runs (its worker start is only
recorded) and nothing of 抖音 / 小红书 can start - until the moment the login is written, when their platform gets free
slots:

* the login window's 「保存登录状态」 (``WebLoginBrowser._save`` on a stand-in without a page): the queued 抖音 profile
  tasks are PAUSED before the cookies file is written and none of them ever starts before the user chose; the
  single video is no profile task; the notice counts N / M / K exactly; automatic updates of 抖音 wait;
* 「先暂停这些订阅」 pauses exactly the subscriptions it counted and records them, the timer queues none of them, and
  the 订阅 window's 「恢复登录前暂停的订阅」 brings back exactly those with their tasks; 「照常更新」 resumes the tasks;
* a cookies.txt picked in 设置 + ``_refresh_queued_specs()`` (the 小红书 tasks paused before the scheduler is poked,
  their login still the old one), the lite dialog's cookies.txt, a write that fails (undone), no subscription / task (no
  notice), a login that was there already, and yt-dlp rewriting B站's cookies.txt (no change at all).

v0.13 integration (app): Cookie 状态, 设置 and the lite dialog run the gate before their choice is in use (a choice
that could not be saved undoes it); the tray's 「立即更新全部订阅」 says which subscriptions wait; a gate that paused no
task survives a restart (``first_login_gate.json``: gone after a choice or 退出登录, a damaged file is ignored);
「照常更新」 updates at once what an automatic update held meanwhile; a task running when the login was saved and
queued again before the choice waits too.  Final integration: an unattended start holds a waiting gate's queued task
before it can start (the restore holds the queue until the gate is back), and after a restart a task of a subscription
「先暂停这些订阅」 paused that the exit queued again waits with its subscription.
"""
from __future__ import annotations

import io
import json
import time
import types
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings, app_dir, login_cookie_file
from cozone.core.subscriptions import SubscriptionStore
from cozone.engines import accounts, common
from cozone.engines.douyin_engine import ANON_CAP_REASON
from cozone.gui import login_dialog as ld
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw, ld)

DY = [f"MS4wLjABAAAAgate{i}" for i in range(3)]
XHS = [f"6537bf67000000000400a9{i:02x}" for i in range(2)]
DY_URL = "https://www.douyin.com/user/{}"
XHS_URL = "https://www.xiaohongshu.com/user/profile/{}"
PASTED = DY_URL.format("MS4wLjABAAAApasted")
VIDEO = "https://www.douyin.com/video/7000000000000000001"
# test-only cookies (never a real account)
DY_COOKIES = ("# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tTEST_ONLY_FAKE\n"
              ".douyin.com\tTRUE\t/\tTRUE\t0\tsessionid_ss\tTEST_ONLY_FAKE\n")
XHS_COOKIES = "# Netscape HTTP Cookie File\n.xiaohongshu.com\tTRUE\t/\tTRUE\t0\tweb_session\tTEST_ONLY_FAKE\n"
# (v0.13 final review: the paused tasks - what the user decides on - before the estimate)
NOTICE_DY = ("登录：保存了抖音登录：3 个抖音订阅的下次更新会带小号运行；排队中的 4 个任务已先暂停；"
             "约 2 个订阅会各做一次完整扫描（每个最长 20 分钟）")
NOTICE_XHS = ("登录：保存了小红书登录：2 个小红书订阅的下次更新会带小号运行；排队中的 2 个任务已先暂停；"
              "约 1 个订阅会各做一次完整扫描（每个最长 20 分钟）")
# integration: a gate that paused no task (subscriptions only, K = 0)
NOTICE_DY_SUBS = ("登录：保存了抖音登录：3 个抖音订阅的下次更新会带小号运行；"
                  "约 2 个订阅会各做一次完整扫描（每个最长 20 分钟）")


@pytest.fixture
def app(request):
    return qt_helpers.qapp(request)


def pump(secs: float = 1.2, pred=lambda: False) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < secs:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    QApplication.processEvents()
    return pred()


@pytest.fixture
def win(app, fresh_appdata, og_tmp, monkeypatch):
    """A MainWindow whose scheduler runs; a start is recorded (``w.started``) and the task stays RUNNING."""
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.sub_auto_hours = str(og_tmp / "dl"), False, False, 0
    s.max_tasks = 6
    s.limits = dict(s.limits, douyin=0, xiaohongshu=0)          # nothing of them starts until a test lets it
    w = mw.MainWindow(s)
    w.started = started
    yield w
    close(w)


def _cap_folder(w, k: int, sec: str) -> Path:
    """An author folder an anonymous run left at 抖音's limit (the real finish_listing, as armed_subs.py did)."""
    folder = Path(w.s.out_dir) / "douyin" / f"作者{k}"
    folder.mkdir(parents=True)
    (folder / "20260101_7000000000000000001_1.mp4").write_bytes(b"x")
    accounts.add_key(folder, accounts.account_key("douyin", sec), f"作者{k}")
    em = Emitter(io.StringIO())
    spec = TaskSpec(url=DY_URL.format(sec), platform="douyin", kind="profile", out_dir=w.s.out_dir,
                    options=TaskOptions(stop_on_existing=10))
    common.plan_scan(spec, em, folder, logged_in=False)
    common.finish_listing(em, folder, complete=True, cap=ANON_CAP_REASON, keep_cap=True, quiet_cap=True)
    assert common.IncompleteMarker(folder).read()["kind"] == common.CAP
    return folder


def setup(w) -> types.SimpleNamespace:
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    for uid in XHS:
        w.subs.add(XHS_URL.format(uid))
    for k, sec in enumerate(DY[:2]):
        _cap_folder(w, k, sec)
    w.subs.record_run(XHS_URL.format(XHS[0]), 0, ok=False, error_kind="need_login", error="需要登录")
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (5, 0)
    by_url = {t.spec.url: t for t in w.sched.tasks.values()}
    pasted = w.sched.add(TaskSpec(url=PASTED, platform="douyin", kind="profile", out_dir=w.s.out_dir,
                                  options=TaskOptions()))
    video = w.sched.add(TaskSpec(url=VIDEO, platform="douyin", kind="single", out_dir=w.s.out_dir,
                                 options=TaskOptions()))
    pump(0.3)
    assert all(t.status == S.QUEUED for t in w.sched.tasks.values()) and not w.started
    return types.SimpleNamespace(dy=[by_url[DY_URL.format(s)] for s in DY],
                                 xhs=[by_url[XHS_URL.format(u)] for u in XHS], pasted=pasted, video=video)


class FakeLoginWindow:
    """``WebLoginBrowser._save`` without a page: a logged-in account and the export of test-only cookies."""

    def __init__(self, parent, platform: str, cookies: str = DY_COOKIES):
        self._parent, self.platform, self.cookies = parent, platform, cookies
        self._closed = self.verify = self.accepted = False
        self.account, self.result, self.nickname, self.messages = {}, "", "", []
        self.address = types.SimpleNamespace(text=lambda: "https://www.douyin.com/")

    def parent(self):
        return self._parent

    def refresh_account(self, timeout=4.0):
        return {}

    def decide(self):
        return "logged_in", "测试小号"

    def export_text(self):
        return self.cookies, 2

    def _message(self, kind, title, text):
        self.messages.append((title, text))

    def accept(self):
        self.accepted = True


def back_to_sticky(w) -> None:
    """The short notice on top runs out (what its single-shot timer does)."""
    if w.notices._timer.isActive():
        w.notices._timer.stop()
        w.notices._expire()


def watch_the_write(w, monkeypatch, platform: str = "douyin") -> dict:
    """At the very moment the login is written: the tasks' state, and from then on the platform has free slots."""
    seen: dict = {}
    real = ld.atomic_write_text

    def write(path, text):
        seen.update({t.id: t.status for t in w.sched.tasks.values()})
        real(path, text)
        w.s.limits[platform] = 2

    monkeypatch.setattr(ld, "atomic_write_text", write)
    return seen


def test_saving_the_first_login_pauses_the_queued_tasks_before_it_is_written(win, monkeypatch):
    w = win
    t = setup(w)
    seen = watch_the_write(w, monkeypatch)
    fake = FakeLoginWindow(w, "douyin")
    assert ld.WebLoginBrowser._save(fake) == "saved" and fake.accepted
    assert login_cookie_file("douyin").read_text("utf-8") == DY_COOKIES
    gated = t.dy + [t.pasted]
    assert {seen[x.id] for x in gated} == {S.PAUSED}, "paused before the login was written"
    assert seen[t.video.id] == S.QUEUED and {seen[x.id] for x in t.xhs} == {S.QUEUED}
    # the scheduler has free 抖音 slots now: the single video starts, no profile task does before the choice
    assert pump(2.0, lambda: t.video.id in w.started)
    assert not ({x.id for x in gated} & set(w.started)) and all(x.status == S.PAUSED for x in gated)
    assert all(x.message == MS.GATE_TASK_WAIT for x in gated)
    assert w.notices.current == NOTICE_DY
    assert w.notices.action_labels == ["先暂停这些订阅", "照常更新"]
    # automatic updates of 抖音 wait for the choice (a subscription added meanwhile too)
    w.subs.add(DY_URL.format("MS4wLjABAAAAlater"))
    assert w.update_subscriptions([w.subs.find(DY_URL.format("MS4wLjABAAAAlater"))], auto=True) == (0, 0)
    assert w._last_queue["gated"] == {"douyin": 1}
    assert "1 个抖音订阅等通知栏里的选择（刚保存了登录）" in w.notices.texts()[-1]
    assert w.notices.sticky == NOTICE_DY, "a short notice: the first-login notice comes back after it"
    back_to_sticky(w)
    # 登录管理 closes: the change is seen again, but the gate ran already (one notice)
    w._refresh_queued_specs()
    assert sum(1 for x in w.notices.texts() if x.startswith("登录：保存了抖音登录")) == 1

    # 「先暂停这些订阅」: exactly the three it counted are paused and recorded; the tasks stay paused
    assert w.notices.trigger_action(0)
    subs = [w.subs.find(DY_URL.format(s)) for s in DY]
    assert all(s.paused and s.login_paused > 0 for s in subs)
    later = w.subs.find(DY_URL.format("MS4wLjABAAAAlater"))
    assert not later.paused and not later.login_paused
    assert all(not w.subs.find(XHS_URL.format(u)).paused for u in XHS)
    assert [x.message for x in t.dy] == [MS.GATE_TASK_SUBS] * 3 and t.pasted.message == MS.GATE_TASK_HAND
    assert all(x.status == S.PAUSED for x in gated) and not ({x.id for x in gated} & set(w.started))
    assert "已暂停 3 个抖音订阅（排队的 4 个任务也保持暂停）" in w.notices.texts()[-1]
    saved = SubscriptionStore.load()
    assert sorted(s.ident for s in saved.items if s.login_paused) == sorted(DY)
    # the timer queues none of them
    w.s.sub_auto_hours, w.s.sub_last_auto_run = 1, 0.0
    before = set(w.sched.tasks)
    w._queue_due_subscriptions(time.time())
    assert not any(w.sched.tasks[i].spec.url in [DY_URL.format(s) for s in DY] for i in set(w.sched.tasks) - before)

    # the 订阅 window: 「恢复登录前暂停的订阅」 brings back exactly those, with their tasks
    dlg = w._open_subscriptions()
    try:
        assert dlg.btn_restore_login.isVisible() and dlg.btn_restore_login.text() == "恢复登录前暂停的订阅"
        assert dlg.restore_login_paused() == "已恢复 3 个登录前暂停的订阅，继续了 3 个任务"
        assert all(not s.paused and not s.login_paused for s in subs)
        assert not dlg.btn_restore_login.isVisible()
    finally:
        dlg.close()
    assert all(x.status in (S.QUEUED, S.RUNNING) for x in t.dy)
    assert t.pasted.status == S.PAUSED and t.pasted.message == MS.GATE_TASK_HAND, "a pasted task is no subscription's"
    assert not any(s.login_paused for s in SubscriptionStore.load().items)


def test_a_closed_first_login_notice_comes_back_when_an_update_waits_for_it(win, monkeypatch):
    """The notice closed with ✕ before choosing: the next automatic update of 抖音 that waits for the choice brings it
    back with its two buttons (else nothing but a restart could end the wait); one still on the bar stays as it is."""
    w = win
    t = setup(w)
    watch_the_write(w, monkeypatch)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    key = MS.SubscriptionsMixin._gate_key("douyin")
    w.subs.add(DY_URL.format("MS4wLjABAAAAlater"))
    later = w.subs.find(DY_URL.format("MS4wLjABAAAAlater"))
    assert w.update_subscriptions([later], auto=True) == (0, 0)
    back_to_sticky(w)
    assert w.notices.sticky == NOTICE_DY and w.notices.count_of(key) == 1, "still there: not pushed again"
    w.notices.clear()                                          # ✕
    assert w.notices.sticky == "" and w.notices.action_labels == []
    assert w.update_subscriptions([later], auto=True) == (0, 0) and w._last_queue["gated"] == {"douyin": 1}
    back_to_sticky(w)
    assert w.notices.sticky == NOTICE_DY and w.notices.action_labels == ["先暂停这些订阅", "照常更新"]
    w.s.limits["douyin"] = 10
    assert w.notices.trigger_action(1) and pump(3.0, lambda: {x.id for x in t.dy} <= set(w.started))


def test_resuming_a_login_paused_subscription_by_hand_brings_its_task_back(win, monkeypatch):
    """「先暂停这些订阅」, then the 订阅 window's 恢复 of one of them by hand: its paused task goes on too (it used to
    stay paused, and every later update skipped the subscription as already queued); the others keep their record."""
    w = win
    t = setup(w)
    watch_the_write(w, monkeypatch)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert w.notices.trigger_action(0)
    one = w.subs.find(DY_URL.format(DY[0]))
    dlg = w._open_subscriptions()
    try:
        assert dlg.set_paused([one], False) == 1
        assert not one.paused and not one.login_paused
        assert t.dy[0].status in (S.QUEUED, S.RUNNING), "its task goes on"
        assert all(x.status == S.PAUSED and x.message == MS.GATE_TASK_SUBS for x in t.dy[1:])
        assert dlg.btn_restore_login.isVisible(), "two are left for the button"
        assert dlg.restore_login_paused() == "已恢复 2 个登录前暂停的订阅，继续了 2 个任务"
    finally:
        dlg.close()
    assert t.pasted.status == S.PAUSED and t.pasted.message == MS.GATE_TASK_HAND


def test_a_restore_keeps_the_notice_of_a_later_first_login(win, monkeypatch):
    """A subscription still paused from an earlier first login, and a newer first login of 抖音 waits for its choice:
    「恢复登录前暂停的订阅」 brings that subscription back, the newer notice and its wait stay."""
    w = win
    setup(w)
    w.subs.add(DY_URL.format("MS4wLjABAAAAearlier"))
    old = w.subs.find(DY_URL.format("MS4wLjABAAAAearlier"))
    old.paused, old.login_paused = True, time.time() - 86400      # (「先暂停这些订阅」 of an earlier login)
    watch_the_write(w, monkeypatch)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert w.notices.sticky == NOTICE_DY
    assert w._restore_login_paused() == "已恢复 1 个登录前暂停的订阅"
    assert not old.paused and "douyin" in w._gates()
    back_to_sticky(w)
    assert w.notices.sticky == NOTICE_DY and w.notices.action_labels == ["先暂停这些订阅", "照常更新"]


def test_go_on_as_usual_resumes_the_paused_tasks(win, monkeypatch):
    w = win
    t = setup(w)
    watch_the_write(w, monkeypatch)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    pump(0.6)
    gated = t.dy + [t.pasted]
    assert all(x.status == S.PAUSED for x in gated) and w.notices.action_labels[1] == "照常更新"
    w.s.limits["douyin"] = 10
    assert w.notices.trigger_action(1)
    assert w.notices.current == "登录：抖音照常更新：继续了 4 个排队的任务，订阅的下次更新带小号运行"
    assert pump(3.0, lambda: {x.id for x in gated} <= set(w.started)), "they go on, with the login now"
    assert all(x.spec.cookies for x in gated)
    assert not any(s.paused or s.login_paused for s in w.subs.items)
    assert w.update_subscriptions([w.subs.find(XHS_URL.format(XHS[0]))], auto=True) == (0, 1)   # (still queued)


def test_a_cookies_file_picked_in_the_settings_pauses_before_the_poke(win, monkeypatch, og_tmp):
    w = win
    t = setup(w)
    picked = og_tmp / "xhs_cookies.txt"
    picked.write_text(XHS_COOKIES, "utf-8")
    real_poke = w.sched.poke

    def poke():                                       # the scheduler gets free 小红书 slots right as it is poked
        w.s.limits["xiaohongshu"] = 2
        real_poke()

    monkeypatch.setattr(w.sched, "poke", poke)
    w.s.cookies["xiaohongshu"] = {"mode": "file", "file": str(picked), "browser": "firefox"}   # (设置 → OK)
    w._refresh_queued_specs()
    assert all(x.status == S.PAUSED and x.message == MS.GATE_TASK_WAIT for x in t.xhs)
    assert all(not x.spec.cookies for x in t.xhs), "paused before the queued tasks took the new login"
    assert w.notices.current == NOTICE_XHS
    pump(1.5)
    assert not ({x.id for x in t.xhs} & set(w.started))
    assert all(x.status == S.QUEUED for x in t.dy + [t.pasted]), "抖音 is not concerned"


def test_the_lite_dialogs_cookies_file_runs_the_gate_before_it_is_set(win, og_tmp):
    w = win
    t = setup(w)
    picked = og_tmp / "dy_cookies.txt"
    picked.write_text(DY_COOKIES, "utf-8")
    seen: list = []
    real = w._first_login_gate

    def gate(platform, how="export"):
        seen.append((platform, how, w.s.cookie_choice(platform).mode))
        return real(platform, how)

    w._first_login_gate = gate
    d = ld.ManualLoginDialog("douyin", w)
    try:
        d.apply_cookie_file(str(picked))
    finally:
        d.deleteLater()
    assert seen == [("douyin", "file", "auto")], "called before the cookie choice changed"
    assert all(x.status == S.PAUSED for x in t.dy + [t.pasted])
    assert w.notices.current == NOTICE_DY


def test_the_lite_dialogs_browser_option_runs_the_gate_before_it_is_set(win):
    """「使用 Firefox 的登录状态」 of the lite dialog: the gate runs while the old choice is still the one in use."""
    w = win
    t = setup(w)
    seen: list = []
    real = w._first_login_gate

    def gate(platform, how="export"):
        seen.append((platform, how, w.s.cookie_choice(platform).mode))
        return real(platform, how)

    w._first_login_gate = gate
    d = ld.ManualLoginDialog("xiaohongshu", w)
    try:
        d.use_browser("firefox")
    finally:
        d.deleteLater()
    assert seen == [("xiaohongshu", "browser", "auto")] and w.s.cookie_choice("xiaohongshu").mode == "browser"
    assert all(x.status == S.PAUSED and x.message == MS.GATE_TASK_WAIT for x in t.xhs)
    assert w.notices.current == NOTICE_XHS


def test_a_login_that_could_not_be_written_undoes_the_pause(win, monkeypatch):
    w = win
    t = setup(w)

    def broken(path, text):
        raise OSError("磁盘已满（测试）")

    monkeypatch.setattr(ld, "atomic_write_text", broken)
    fake = FakeLoginWindow(w, "douyin")
    assert ld.WebLoginBrowser._save(fake) == "error" and fake.messages[-1][0] == "保存失败"
    assert all(x.status == S.QUEUED for x in t.dy + [t.pasted]), "the tasks go on as before"
    assert not w.notices.sticky.startswith("登录：保存了抖音登录")
    assert not login_cookie_file("douyin").exists()
    # the next try is a first login again
    monkeypatch.undo()
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert all(x.status == S.PAUSED for x in t.dy + [t.pasted])


def test_no_subscription_and_no_task_says_nothing(win):
    w = win
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert not any("保存了抖音登录" in x for x in w.notices.texts())
    w._refresh_queued_specs()
    assert not any("保存了抖音登录" in x for x in w.notices.texts())


def test_a_login_already_in_use_is_no_first_login(win):
    w = win
    login_cookie_file("douyin").write_text(DY_COOKIES, "utf-8")
    t = setup(w)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"     # 重新登录
    assert all(x.status == S.QUEUED for x in t.dy + [t.pasted])
    assert not any("保存了抖音登录" in x for x in w.notices.texts())


def test_yt_dlp_writing_the_bilibili_cookies_back_is_no_login_change(win):
    w = win
    setup(w)
    f = login_cookie_file("bilibili")
    f.write_text("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t1893456000\tSESSDATA\taaaa1111\n", "utf-8")
    w._refresh_queued_specs()
    before = list(w.notices.texts())
    f.write_text("# Netscape HTTP Cookie File\n# yt-dlp\n.bilibili.com\tTRUE\t/\tTRUE\t1893456000\tSESSDATA\taaaa1111\n"
                 ".bilibili.com\tTRUE\t/\tFALSE\t1893456000\tbuvid3\tfp\n", "utf-8")
    assert w._note_login_changes() == []
    w._refresh_queued_specs()
    assert w.notices.texts() == before and all(t.status == S.QUEUED for t in w.sched.tasks.values())


def test_nothing_chosen_survives_a_restart(win, monkeypatch, og_tmp):
    """Nothing clicked, then the app restarts (autostart at boot): the tasks come back PAUSED with their note, the
    start brings the notice back with its buttons (integration: right after the task list is restored, no longer at
    the first minute's tick), and 抖音's automatic updates wait again."""
    w = win
    t = setup(w)
    watch_the_write(w, monkeypatch)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    w._save_tasks(force=True)
    s2 = Settings.load()
    s2.out_dir, s2.restore_tasks, s2.check_updates, s2.sub_auto_hours, s2.max_tasks = w.s.out_dir, True, False, 0, 0
    w2 = mw.MainWindow(s2)
    try:
        back = {x.spec.url: x for x in w2.sched.tasks.values()}
        gated = [back[x.spec.url] for x in t.dy + [t.pasted]]
        assert all(x.status == S.PAUSED and x.message == MS.GATE_TASK_WAIT for x in gated)
        assert w2.notices.sticky == NOTICE_DY and w2.notices.action_labels == ["先暂停这些订阅", "照常更新"]
        w2._auto_update_tick()
        assert sum(1 for x in w2.notices.texts() if x.startswith("登录：保存了抖音登录")) == 1, "not twice"
        assert w2.notices.sticky == NOTICE_DY
        w2.subs.add(DY_URL.format("MS4wLjABAAAAafter"))
        assert w2.update_subscriptions([w2.subs.find(DY_URL.format("MS4wLjABAAAAafter"))], auto=True) == (0, 0)
        assert w2._last_queue["gated"] == {"douyin": 1}
        back_to_sticky(w2)
        assert w2.notices.trigger_action(1) and all(x.status == S.QUEUED for x in gated), "照常更新 after the restart"
        w2._auto_update_tick()                                   # (once per start)
        assert w2.notices.sticky != NOTICE_DY
    finally:
        close(w2)


# ====================================================================== v0.13 integration (app): the gate's gaps
def subs_only(w) -> None:
    """Three 抖音 subscriptions (two author folders at the anonymous limit) and no task: a gate pauses nothing."""
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    for k, sec in enumerate(DY[:2]):
        _cap_folder(w, k, sec)


def gate_record() -> dict | None:
    f = app_dir() / MS.GATE_FILE
    return json.loads(f.read_text("utf-8"))["gates"] if f.exists() else None


def recording_gate(w) -> list:
    """``w._first_login_gate`` wrapped: (platform, how, the cookie mode in use when it ran)."""
    seen: list = []
    real = w._first_login_gate

    def gate(platform, how="export"):
        seen.append((platform, how, w.s.cookie_choice(platform).mode))
        return real(platform, how)

    w._first_login_gate = gate
    return seen


def restart(w) -> "mw.MainWindow":
    """The app starts again on the same APPDATA (autostart at boot: nobody chose in the notice)."""
    w._save_tasks(force=True)
    s2 = Settings.load()
    s2.out_dir, s2.restore_tasks, s2.check_updates, s2.sub_auto_hours, s2.max_tasks = w.s.out_dir, True, False, 0, 0
    return mw.MainWindow(s2)


def close(w2) -> None:
    w2._shutdown()
    w2.hide()
    w2.deleteLater()
    qt_helpers.flush_deferred_deletes()


def test_a_cookies_file_picked_in_cookie_status_runs_the_gate_before_it_is_in_use(win, og_tmp):
    """Cookie 状态 writes the main window's live settings while the window stays open, and queued tasks read them when
    they start: the gate runs before the choice changes (not only when the window closes), and the close runs no
    second one."""
    from cozone.gui import cookie_dialog as CD

    w = win
    t = setup(w)
    picked = og_tmp / "dy_cookies.txt"
    picked.write_text(DY_COOKIES, "utf-8")
    seen = recording_gate(w)
    gated = t.dy + [t.pasted]
    dlg = CD.CookieStatusDialog(w, w.s)
    try:
        assert dlg.wait_idle(10)
        assert dlg.apply_cookie_file("douyin", str(picked))
        assert seen == [("douyin", "file", "auto")], "the gate ran while the old choice was in use"
        assert w.s.cookie_choice("douyin").mode == "file" and w._login_in_use("douyin")
        assert all(x.status == S.PAUSED and x.message == MS.GATE_TASK_WAIT for x in gated)
        assert w.notices.current == NOTICE_DY
        w.s.limits["douyin"] = 2                         # free 抖音 slots while the window is still open
        assert pump(2.0, lambda: t.video.id in w.started)
        assert not ({x.id for x in gated} & set(w.started))
    finally:
        dlg.wait_idle(10)
        dlg.close()
        dlg.deleteLater()
    w._refresh_queued_specs()                            # (what _open_cookie_status does when the window closes)
    assert sum(1 for x in w.notices.texts() if x.startswith("登录：保存了抖音登录")) == 1
    assert all(x.status == S.PAUSED for x in gated) and gate_record()["douyin"]["subs"]


def test_a_cookie_status_choice_that_could_not_be_saved_undoes_the_gate(win, og_tmp, monkeypatch):
    from cozone.gui import cookie_dialog as CD

    w = win
    t = setup(w)
    picked = og_tmp / "dy_cookies.txt"
    picked.write_text(DY_COOKIES, "utf-8")
    real_save = w.s.save

    def broken():
        raise OSError("磁盘已满（测试）")

    warned: list = []
    monkeypatch.setattr(w.s, "save", broken)
    monkeypatch.setattr(CD.QMessageBox, "warning", lambda parent, title, text, *a: warned.append((title, text)))
    dlg = CD.CookieStatusDialog(w, w.s)
    try:
        assert dlg.wait_idle(10)
        assert not dlg.apply_cookie_file("douyin", str(picked))
    finally:
        dlg.wait_idle(10)
        dlg.close()
        dlg.deleteLater()
    assert warned == [("保存失败", "无法保存 Cookie 设置：磁盘已满（测试）")]
    assert w.s.cookie_choice("douyin").mode == "auto" and not w._login_in_use("douyin"), "the old choice is kept"
    assert all(x.status == S.QUEUED for x in t.dy + [t.pasted]), "the tasks go on as before"
    assert not w.notices.sticky.startswith("登录：保存了抖音登录") and gate_record() is None
    # the next try is a first login again
    monkeypatch.setattr(w.s, "save", real_save)
    dlg = CD.CookieStatusDialog(w, w.s)
    try:
        assert dlg.apply_cookie_file("douyin", str(picked))
    finally:
        dlg.wait_idle(10)
        dlg.close()
        dlg.deleteLater()
    assert all(x.status == S.PAUSED for x in t.dy + [t.pasted]) and w.notices.current == NOTICE_DY


def test_the_lite_dialogs_choice_that_could_not_be_saved_undoes_the_gate(win, og_tmp, monkeypatch):
    w = win
    t = setup(w)
    picked = og_tmp / "xhs_cookies.txt"
    picked.write_text(XHS_COOKIES, "utf-8")

    def broken():
        raise OSError("磁盘已满（测试）")

    real_save = w.s.save
    monkeypatch.setattr(w.s, "save", broken)
    d = ld.ManualLoginDialog("xiaohongshu", w)
    try:
        d.apply_cookie_file(str(picked))
        assert d.result() == 0, "the dialog stays open"
    finally:
        d.deleteLater()
        monkeypatch.setattr(w.s, "save", real_save)
    assert w.s.cookie_choice("xiaohongshu").mode == "auto" and not w._login_in_use("xiaohongshu")
    assert all(x.status == S.QUEUED for x in t.xhs) and gate_record() is None


def test_the_settings_dialog_runs_the_gate_before_the_new_choice_is_applied(win, og_tmp, monkeypatch):
    """设置 → 登录 / Cookie: a first 小红书 cookies.txt pauses the queued 小红书 tasks before the new settings are in
    use (the dialog writes the live settings itself), the window's close runs no second gate; 抖音 is not concerned."""
    from cozone.core import autostart
    from cozone.gui import settings_dialog as SD

    w = win
    t = setup(w)
    monkeypatch.setattr(autostart, "set_enabled", lambda on: pytest.fail("the registry is never touched"))
    picked = og_tmp / "xhs_cookies.txt"
    picked.write_text(XHS_COOKIES, "utf-8")
    seen = recording_gate(w)
    # (the dialog's 同时下载 boxes start at 1: its save would turn the fixture's 0 into 1, and a 抖音 task could start
    # between the save and the checks below - the scheduler keeps the fixture's limits here)
    monkeypatch.setattr(w.sched, "get_limits", lambda: (6, {"douyin": 0, "xiaohongshu": 0}))
    dlg = SD.SettingsDialog(w.s, w)
    try:
        mode, _br, fl = dlg._ckw["xiaohongshu"]
        mode.setCurrentIndex(mode.findData("file"))
        fl.setText(str(picked))
        dlg._save()
        assert dlg.result() == 1
    finally:
        dlg.deleteLater()
    assert seen == [("xiaohongshu", "file", "auto")], "the gate ran before the choice was applied"
    assert w.s.cookie_choice("xiaohongshu").mode == "file" and w._login_in_use("xiaohongshu")
    assert all(x.status == S.PAUSED and x.message == MS.GATE_TASK_WAIT for x in t.xhs)
    assert all(not x.spec.cookies for x in t.xhs) and w.notices.current == NOTICE_XHS
    w._refresh_queued_specs()                            # (what _open_settings does after 保存)
    assert sum(1 for x in w.notices.texts() if x.startswith("登录：保存了小红书登录")) == 1
    assert all(x.status == S.QUEUED for x in t.dy + [t.pasted]), "抖音 is not concerned"
    # a login already in use: another cookies.txt is no first login
    other = og_tmp / "xhs_cookies2.txt"
    other.write_text(XHS_COOKIES, "utf-8")
    seen.clear()
    dlg = SD.SettingsDialog(w.s, w)
    try:
        dlg._ckw["xiaohongshu"][2].setText(str(other))
        dlg._save()
    finally:
        dlg.deleteLater()
    assert seen == [] and w.s.cookie_choice("xiaohongshu").file == str(other)


def test_the_settings_dialog_switching_to_auto_with_a_login_export_runs_the_gate(win, monkeypatch):
    """不使用 → 自动 while the login window's export is there: a first login too (``how`` "auto")."""
    from cozone.core import autostart
    from cozone.gui import settings_dialog as SD

    w = win
    monkeypatch.setattr(autostart, "set_enabled", lambda on: pytest.fail("the registry is never touched"))
    w.s.cookies["douyin"] = {"mode": "none", "browser": "firefox", "file": ""}
    login_cookie_file("douyin").write_text(DY_COOKIES, "utf-8")
    w._note_gate_logins()                                # (the start-up look: no login in use)
    t = setup(w)
    seen = recording_gate(w)
    dlg = SD.SettingsDialog(w.s, w)
    try:
        mode = dlg._ckw["douyin"][0]
        mode.setCurrentIndex(mode.findData("auto"))
        dlg._save()
    finally:
        dlg.deleteLater()
    assert seen == [("douyin", "auto", "none")]
    assert all(x.status == S.PAUSED for x in t.dy + [t.pasted]) and w.notices.current == NOTICE_DY


def test_the_tray_update_says_that_the_subscriptions_wait_for_the_choice(win, monkeypatch):
    """托盘「立即更新全部订阅」 while the gate holds every subscription it would update: the balloon says why (it said
    「0 个订阅都已在队列中，没有新任务。」); with queued ones too, both are named."""
    w = win
    subs_only(w)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert w.notices.current == NOTICE_DY_SUBS and w.notices.action_labels == ["先暂停这些订阅", "照常更新"]
    balloons: list = []
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: balloons.append((title, text)))
    w._update_all_from_tray()
    assert balloons == [("订阅更新", "没有新任务：3 个抖音订阅等通知栏里的选择（刚保存了登录）。")]
    back_to_sticky(w)
    assert w.notices.sticky == NOTICE_DY_SUBS
    w.subs.add(XHS_URL.format(XHS[0]))
    assert w.update_subscriptions([w.subs.find(XHS_URL.format(XHS[0]))], auto=True) == (1, 0)    # (now queued)
    balloons.clear()
    w._update_all_from_tray()
    assert balloons == [("订阅更新", "没有新任务：1 个已在队列中；3 个抖音订阅等通知栏里的选择（刚保存了登录）。")]


def test_a_gate_that_paused_no_task_survives_a_restart(win):
    """Only subscriptions counted (K = 0), nothing chosen, then a restart: the gate is on disk, so the start brings the
    notice back with both buttons and 抖音's automatic updates still wait; 「照常更新」 then updates the one held after
    the restart at once and the record goes."""
    w = win
    subs_only(w)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert w.notices.current == NOTICE_DY_SUBS
    rec = gate_record()
    assert set(rec) == {"douyin"} and sorted(rec["douyin"]["subs"]) == sorted(s.key for s in w.subs.items)
    w2 = restart(w)
    try:
        assert w2.notices.sticky == NOTICE_DY_SUBS and w2.notices.action_labels == ["先暂停这些订阅", "照常更新"]
        w2._auto_update_tick()                           # (the first minute's tick: nothing twice)
        assert sum(1 for x in w2.notices.texts() if x.startswith("登录：保存了抖音登录")) == 1
        one = w2.subs.find(DY_URL.format(DY[0]))
        assert w2.update_subscriptions([one], auto=True) == (0, 0) and w2._last_queue["gated"] == {"douyin": 1}
        assert gate_record()["douyin"]["held"] == [one.key]
        back_to_sticky(w2)
        assert w2.notices.trigger_action(1)              # 「照常更新」
        assert gate_record() is None
        assert [t.spec.url for t in w2.sched.tasks.values()] == [one.url], "the held one updates now"
        assert w2.notices.current == "登录：抖音照常更新：订阅的下次更新带小号运行；等待中的 1 个订阅现在更新"
        assert w2.update_subscriptions([w2.subs.find(DY_URL.format(DY[1]))], auto=True) == (1, 0), "no wait any more"
    finally:
        close(w2)


def test_a_gate_that_comes_back_holds_what_was_queued_meanwhile(win):
    """The recorded gate comes back at the start and the platform's queued profile tasks wait too, as when it ran -
    one the exit interrupted, or one v0.12 queued with the login during a rollback - before 「继续队列」 could start
    them; 「照常更新」 lets it go."""
    w = win
    subs_only(w)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"      # (K = 0)
    w.sched.add(TaskSpec(url=DY_URL.format(DY[0]), platform="douyin", kind="profile", out_dir=w.s.out_dir,
                         cookies=w.s.cookie_spec("douyin"), options=TaskOptions()))
    w2 = restart(w)
    try:
        (t,) = [x for x in w2.sched.tasks.values() if x.unfinished]
        assert t.spec.cookies and t.status == S.PAUSED and t.message == MS.GATE_TASK_WAIT, (t.status, t.message)
        w2._set_paused(False)                            # 「继续队列」 before the first minute's tick
        w2._auto_update_tick()
        assert t.status == S.PAUSED
        assert w2.notices.sticky == NOTICE_DY_SUBS.replace("；约 2 个", "；排队中的 1 个任务已先暂停；约 2 个")
        assert w2.notices.action_labels == ["先暂停这些订阅", "照常更新"]
        assert w2.notices.trigger_action(1) and t.status == S.QUEUED
    finally:
        close(w2)


@pytest.mark.parametrize("end", ["pause", "go", "logout"])
def test_the_gate_record_goes_with_the_choice_or_the_login(win, end):
    """「先暂停这些订阅」, 「照常更新」 or 退出登录 (登录管理 closes): the record is gone, a restart brings no
    notice."""
    w = win
    t = setup(w)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    w._refresh_queued_specs()                            # (登录管理 closes after the save)
    assert set(gate_record()) == {"douyin"}
    gated = t.dy + [t.pasted]
    if end == "pause":
        assert w.notices.trigger_action(0)
    elif end == "go":
        assert w.notices.trigger_action(1)
    else:
        ld.logout("douyin", w.s)
        w._refresh_queued_specs()
        assert "douyin" not in w._gates()
        assert w.notices.current == "登录：抖音已经没有登录：登录前暂停的 4 个任务照常继续（不带登录）"
        assert all(x.status == S.QUEUED and not x.spec.cookies for x in gated), "they go on as they were queued"
        w.update_subscriptions([w.subs.find(XHS_URL.format(XHS[0]))], auto=True)
        assert "douyin" not in w._last_queue["gated"]
    assert gate_record() is None
    w2 = restart(w)
    try:
        w2._auto_update_tick()
        assert "douyin" not in w2._gates() and not any("保存了抖音登录" in x for x in w2.notices.texts())
    finally:
        close(w2)


def test_a_recorded_gate_whose_login_is_gone_at_the_start_is_dropped(win):
    w = win
    subs_only(w)
    (app_dir() / MS.GATE_FILE).write_text(json.dumps({"format": MS.GATE_FORMAT, "version": MS.GATE_VERSION, "gates": {
        "douyin": {"at": time.time(), "subs": [s.key for s in w.subs.items], "held": []}}}), "utf-8")
    assert not w._login_in_use("douyin")
    w2 = restart(w)
    try:
        w2._auto_update_tick()
        assert not w2._gates() and gate_record() is None
        assert w2.update_subscriptions(list(w2.subs.items), auto=True) == (3, 0)
    finally:
        close(w2)


@pytest.mark.parametrize("text", ["{", "[]", "\udcff", json.dumps({"format": "other", "version": 1, "gates": {}}),
                                  json.dumps({"format": MS.GATE_FORMAT, "version": 99, "gates": {"douyin": {}}}),
                                  json.dumps({"format": MS.GATE_FORMAT, "version": MS.GATE_VERSION,
                                              "gates": {"douyin": {"subs": "x"}, "weibo": {"subs": []}}})],
                         ids=["cut", "list", "not-utf8", "other-file", "newer-version", "bad-entries"])
def test_a_damaged_or_unknown_gate_record_is_ignored(win, text):
    w = win
    subs_only(w)
    login_cookie_file("douyin").write_text(DY_COOKIES, "utf-8")
    f = app_dir() / MS.GATE_FILE
    f.write_bytes(text.encode("utf-8", "surrogateescape"))
    w2 = restart(w)
    try:
        w2._auto_update_tick()
        assert not w2._gates() and not any("保存了抖音登录" in x for x in w2.notices.texts())
        assert f.read_bytes() == text.encode("utf-8", "surrogateescape"), "left as it is"
        assert w2.update_subscriptions(list(w2.subs.items), auto=True) == (3, 0)
    finally:
        close(w2)


def test_go_on_as_usual_updates_the_subscriptions_an_automatic_update_held(win):
    """While the gate waits, the timer's batch holds 抖音's due subscriptions and marks them checked (their interval
    starts again): 「照常更新」 updates exactly those at once, as an automatic batch, not an interval later."""
    w = win
    subs_only(w)
    w.subs.add(XHS_URL.format(XHS[0]))
    own = w.subs.find(DY_URL.format(DY[2]))
    own.interval_hours = 6
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    w.s.sub_auto_hours, w.s.sub_last_auto_run = 1, 0.0
    now = time.time()
    assert w._queue_due_subscriptions(now)
    assert [t.spec.url for t in w.sched.tasks.values()] == [XHS_URL.format(XHS[0])]
    assert w._last_queue["gated"] == {"douyin": 3} and all(s.last_check == now for s in w.subs.items)
    assert sorted(gate_record()["douyin"]["held"]) == sorted(s.key for s in w.subs.items if s.platform == "douyin")
    before = set(w.sched.tasks)
    back_to_sticky(w)
    assert w.notices.trigger_action(1)
    new = [w.sched.tasks[i] for i in set(w.sched.tasks) - before]
    assert sorted(x.spec.url for x in new) == sorted(DY_URL.format(s) for s in DY)
    assert all(x.priority == S.PRIORITY_AUTO and x.id in w._auto_ids for x in new) and {x.id for x in new} <= \
        w._auto_batch, "one automatic batch (its 「新」 marks, its notice)"
    assert w.notices.current == "登录：抖音照常更新：订阅的下次更新带小号运行；等待中的 3 个订阅现在更新"
    assert not w._queue_due_subscriptions(now + 60), "the next tick queues none of them again"


def test_a_task_that_ran_without_the_login_and_is_queued_again_waits_too(win):
    """A profile task running (without the login) when the login is saved goes on as it started; if it is queued
    again while the gate waits (an automatic retry 20 s later, the watchdog), its next start would take the login: it
    is paused like the queued ones, the notice counts it (its buttons stay) and 「照常更新」 lets it go on.  One that
    ends as it started is left alone."""
    w = win
    t = setup(w)
    w.s.limits["douyin"] = 1
    assert pump(3.0, lambda: t.pasted.id in w.started), "the pasted profile (normal priority) starts first"
    w.s.limits["douyin"] = 0
    assert t.pasted.status == S.RUNNING
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    k3 = NOTICE_DY.replace("排队中的 4 个任务", "排队中的 3 个任务")
    assert w.notices.current == k3 and t.pasted.status == S.RUNNING
    with w.sched._lock:                                  # what an automatic retry leaves (scheduler._finish)
        t.pasted.status, t.pasted.not_before = S.QUEUED, time.time() + 60
    w.bridge.changed.emit(t.pasted)
    assert pump(1.0, lambda: t.pasted.status == S.PAUSED)
    assert t.pasted.message == MS.GATE_TASK_WAIT and w.notices.current == NOTICE_DY
    assert w.notices.action_labels == ["先暂停这些订阅", "照常更新"] and w.notices.count_of(MS.SubscriptionsMixin
                                                                                    ._gate_key("douyin")) == 1
    w.s.limits["douyin"] = 10
    assert w.notices.trigger_action(1) and pump(3.0, lambda: {x.id for x in t.dy + [t.pasted]} <= set(w.started))
    # 小红书: one that ends as it started is not watched any more - the user's 重试 later is the user's
    w.s.limits["xiaohongshu"] = 1
    assert pump(3.0, lambda: any(x.id in w.started for x in t.xhs))
    w.s.limits["xiaohongshu"] = 0
    ran, other = sorted(t.xhs, key=lambda x: x.id not in w.started)
    picked = Path(w.s.out_dir).parent / "xhs_cookies.txt"
    picked.write_text(XHS_COOKIES, "utf-8")
    d = ld.ManualLoginDialog("xiaohongshu", w)
    try:
        d.apply_cookie_file(str(picked))
    finally:
        d.deleteLater()
    assert other.status == S.PAUSED and ran.status == S.RUNNING and w._gate_watched() == {ran.id: MS.GATE_TASK_WAIT}
    with w.sched._lock:
        ran.status, ran.ended = S.DONE, time.time()
    w.bridge.changed.emit(ran)
    assert pump(1.0, lambda: ran.id not in w._gate_watched())
    w.sched.retry(ran.id)                                # (右键「重试」)
    pump(0.5)
    assert ran.status == S.QUEUED and ran.message != MS.GATE_TASK_WAIT


# ---------------------------------------------------------------- (review) the watch of the running ones, the record
def requeue(w, st) -> None:
    """What an automatic retry leaves (scheduler._finish): the task queued again, its start a minute later."""
    with w.sched._lock:
        st.status, st.not_before = S.QUEUED, time.time() + 60
    w.bridge.changed.emit(st)


def start_running(w, tasks, n: int) -> None:
    """Let ``n`` 抖音 tasks start (the stand-in worker keeps them RUNNING), then nothing more of 抖音."""
    w.s.limits["douyin"] = n
    assert pump(3.0, lambda: {x.id for x in tasks} <= set(w.started)), [x.status for x in tasks]
    w.s.limits["douyin"] = 0
    assert all(x.status == S.RUNNING for x in tasks)


def test_after_go_on_a_task_that_ran_at_the_login_is_not_held_again(win):
    """「照常更新」 lets the paused tasks go and ends the watch of one that was running when the login was saved: queued
    again later (an automatic retry), it starts with the login like the others - no second notice, no record."""
    w = win
    t = setup(w)
    start_running(w, [t.pasted], 1)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert w._gate_watched() == {t.pasted.id: MS.GATE_TASK_WAIT}
    assert w.notices.trigger_action(1)                   # 「照常更新」
    assert w._gate_watched() == {} and "douyin" not in w._gates()
    requeue(w, t.pasted)
    pump(0.5)
    assert t.pasted.status == S.QUEUED and t.pasted.message != MS.GATE_TASK_WAIT
    assert "douyin" not in w._gates() and gate_record() is None


def test_after_pause_these_subscriptions_the_running_ones_wait_like_their_tasks(win):
    """「先暂停这些订阅」 while subscription tasks still run (started without the login): queued again before their
    subscriptions are back, each waits with the note of the paused subscriptions' tasks (a pasted one with the
    右键「继续」 note), and no new first-login notice comes; one still running when 「恢复登录前暂停的订阅」 brought its
    subscription back is not held any more."""
    w = win
    t = setup(w)
    start_running(w, [t.pasted, t.video, t.dy[0], t.dy[1]], 4)        # (normal priority first, then FIFO)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert t.dy[2].status == S.PAUSED and set(w._gate_watched()) == {t.pasted.id, t.dy[0].id, t.dy[1].id}
    assert w.notices.trigger_action(0)                   # 「先暂停这些订阅」
    assert "douyin" not in w._gates() and gate_record() is None
    requeue(w, t.dy[0])
    requeue(w, t.pasted)
    assert pump(1.0, lambda: t.dy[0].status == S.PAUSED and t.pasted.status == S.PAUSED)
    assert (t.dy[0].message, t.pasted.message) == (MS.GATE_TASK_SUBS, MS.GATE_TASK_HAND)
    assert "douyin" not in w._gates() and gate_record() is None, "no new gate: the choice was made"
    assert not w.notices.current.startswith("登录：保存了抖音登录")
    assert w._restore_login_paused() == "已恢复 3 个登录前暂停的订阅，继续了 2 个任务"
    assert t.dy[0].status == S.QUEUED and t.dy[2].status == S.QUEUED
    assert w._gate_watched() == {}, "the restored subscription's running task goes (the pasted one paused already)"
    requeue(w, t.dy[1])
    pump(0.5)
    assert t.dy[1].status == S.QUEUED and not str(t.dy[1].message or "").startswith(MS.GATE_NOTE)
    assert t.pasted.status == S.PAUSED and t.pasted.message == MS.GATE_TASK_HAND


def test_no_login_left_ends_the_watch_of_the_running_ones(win, monkeypatch):
    """A login that could not be written (the gate is undone), or 退出登录 while the notice waits: a task that was
    running then has no 小号 to be held back from - queued again, it goes on, no notice comes."""
    w = win
    t = setup(w)
    start_running(w, [t.pasted], 1)
    real = ld.atomic_write_text

    def broken(path, text):
        raise OSError("磁盘已满（测试）")

    monkeypatch.setattr(ld, "atomic_write_text", broken)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "error"
    assert w._gate_watched() == {} and "douyin" not in w._gates()
    monkeypatch.setattr(ld, "atomic_write_text", real)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    w._refresh_queued_specs()                            # (登录管理 closes after the save)
    assert w._gate_watched() == {t.pasted.id: MS.GATE_TASK_WAIT}
    ld.logout("douyin", w.s)
    w._refresh_queued_specs()                            # (... and after 退出登录, another visit)
    assert w._gate_watched() == {} and "douyin" not in w._gates()
    requeue(w, t.pasted)
    pump(0.5)
    assert t.pasted.status == S.QUEUED and "douyin" not in w._gates() and gate_record() is None


def test_a_running_task_alone_brings_the_notice_once_it_is_queued_again(win):
    """No subscription and nothing queued, only a profile task running when the first login is saved: nothing to say
    then.  Queued again before any choice (an automatic retry), it waits, and the notice comes now with 「照常更新」 and
    is kept for a restart; 「照常更新」 lets it go."""
    w = win
    st = w.sched.add(TaskSpec(url=PASTED, platform="douyin", kind="profile", out_dir=w.s.out_dir,
                              options=TaskOptions()))
    start_running(w, [st], 1)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert not any("保存了抖音登录" in x for x in w.notices.texts()) and "douyin" not in w._gates()
    assert w._gate_watched() == {st.id: MS.GATE_TASK_WAIT}
    requeue(w, st)
    # (gate-note, v0.13 final review: this notice counts no subscription - the note names its only button)
    assert pump(1.0, lambda: st.status == S.PAUSED) and st.message == MS.GATE_TASK_GO
    assert MS.GATE_TASK_GO == "已暂停（登录前排队）：在通知栏选「照常更新」"
    assert w.notices.current == "登录：保存了抖音登录：排队中的 1 个抖音任务已先暂停（继续后会带小号下载）"
    assert w.notices.action_labels == ["照常更新"] and set(gate_record()) == {"douyin"}
    assert w.notices.trigger_action(0) and st.status == S.QUEUED and gate_record() is None


def test_after_a_restart_the_gate_counts_and_updates_what_it_did_before(win):
    """The record keeps which subscriptions the gate counted and which an automatic update held: after a restart the
    notice counts the same ones (not one added after the login), and 「照常更新」 updates at once the one held before
    the restart too."""
    w = win
    subs_only(w)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    w.subs.add(DY_URL.format("MS4wLjABAAAAlater"))       # (added after the login: not counted)
    one = w.subs.find(DY_URL.format(DY[0]))
    assert w.update_subscriptions([one], auto=True) == (0, 0) and w._last_queue["gated"] == {"douyin": 1}
    w2 = restart(w)
    try:
        assert w2.notices.sticky == NOTICE_DY_SUBS, "the three it counted, not four"
        assert w2.notices.trigger_action(1)              # 「照常更新」
        assert [x.spec.url for x in w2.sched.tasks.values()] == [one.url], "held before the restart: updated now"
        assert gate_record() is None
    finally:
        close(w2)


def test_an_unattended_start_holds_the_queued_task_of_a_waiting_gate_before_it_can_start(win, monkeypatch):
    """Autostart at boot (unattended: the restored queue runs at once) while a first-login gate still waits: a 抖音
    profile task queued at the exit (one the exit interrupted, one v0.12 queued in a rollback) must wait like the paused
    ones - not start with the 小号 between the list's restore and the gate's re-arm (made slow here, as a long list on a
    slow disk is).  (final integration: ``_restore_tasks`` holds the queue until ``_gate_recover`` ran)"""
    from cozone.gui import mw_tasks

    w = win
    subs_only(w)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    st = w.sched.add(TaskSpec(url=DY_URL.format(DY[0]), platform="douyin", kind="profile", out_dir=w.s.out_dir,
                              cookies=w.s.cookie_spec("douyin"), options=TaskOptions()))
    w._save_tasks(force=True)
    real = mw_tasks.TasksMixin._restored_holds

    def slow(self, states):                              # (the scheduler has the tasks by now)
        end = time.monotonic() + 2.0
        while time.monotonic() < end and st.id not in w.started:
            time.sleep(0.01)
        return real(self, states)

    monkeypatch.setattr(mw_tasks.TasksMixin, "_restored_holds", slow)
    s2 = Settings.load()
    s2.out_dir, s2.restore_tasks, s2.check_updates, s2.sub_auto_hours = w.s.out_dir, True, False, 0
    s2.max_tasks, s2.limits = 6, dict(s2.limits, douyin=2)
    w2 = mw.MainWindow(s2, start_in_tray=True)
    try:
        assert st.id not in w.started, "it started with the 小号 before the gate held it"
        t2 = w2.sched.tasks[st.id]
        assert t2.status == S.PAUSED and t2.message == MS.GATE_TASK_WAIT
    finally:
        close(w2)


def test_after_a_restart_a_task_of_a_subscription_paused_before_the_login_still_waits(win):
    """(final integration) 「先暂停这些订阅」 while one of their tasks still ran (without the login), then the app exits
    before it ended - the exit queues it again - and starts again: that task waits like its subscription's paused ones
    (the watch of running tasks lasts one session) instead of starting with the 小号, and 「恢复登录前暂停的订阅」 lets
    it go with them.  One the user let go himself (右键「继续」) is not held again."""
    from cozone.core.task_state import INTERRUPTED_NOTE

    w = win
    t = setup(w)
    start_running(w, [t.pasted, t.video, t.dy[0]], 3)        # (normal priority first, then FIFO)
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"
    assert w.notices.trigger_action(0)                       # 「先暂停这些订阅」
    assert t.dy[0].status == S.RUNNING and w._gate_watched()[t.dy[0].id] == MS.GATE_TASK_SUBS
    assert w.sched.resume(t.dy[1].id) and t.dy[1].status == S.QUEUED     # (right-click 继续: the user's call)
    w2 = restart(w)
    try:
        back = {x.spec.url: x for x in w2.sched.tasks.values()}
        b0, b1, b2 = (back[x.spec.url] for x in t.dy)
        assert (b0.status, b0.message) == (S.PAUSED, MS.GATE_TASK_SUBS), "it ran at the login: not with the 小号 now"
        assert (b2.status, b2.message) == (S.PAUSED, MS.GATE_TASK_SUBS)
        assert b1.status == S.QUEUED and b1.message != MS.GATE_TASK_SUBS, "let go by hand before the exit"
        assert back[t.pasted.spec.url].message == INTERRUPTED_NOTE, "(a pasted one: no subscription paused it)"
        assert w2._restore_login_paused() == "已恢复 3 个登录前暂停的订阅，继续了 2 个任务"
        assert all(x.status == S.QUEUED for x in (b0, b1, b2))
    finally:
        close(w2)


# ====================================================================== the takeover goes into the notice history
def test_a_takeover_is_kept_in_the_notice_history(app, fresh_appdata, og_tmp):
    """(unattended upgrade) The tasks a start took over keep downloading and the notice history says so, with the
    old instance's version - not only the status bar for 15 s."""
    import json

    from cozone.core.settings import tasks_file
    from cozone.gui import app as gui_app
    from cozone.gui import mw_tasks

    states = [S.TaskState(TaskSpec(url=PASTED, platform="douyin", kind="profile", out_dir=str(og_tmp)), status=st)
              for st in (S.QUEUED, S.RUNNING)]
    tasks_file().write_text(json.dumps([t.to_dict() for t in states], ensure_ascii=False), "utf-8")
    guard = gui_app.SingleInstance("og-test-takeover", QApplication.instance(), version="0.13.0",
                                   location=str(og_tmp / "new"))
    guard.took_over = {"answered": True, "version": "0.12.0", "pid": 1, "location": str(og_tmp / "old")}
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.max_tasks = str(og_tmp / "dl"), True, False, 0
    w = mw.MainWindow(s, resume_restored=True)
    try:
        assert not w.sched.paused
        assert w.statusBar().currentMessage() == mw.RESTORE_TAKEOVER_HINT.format(n=2)     # (15 s)
        notice = "已接管另一个 COZONE（v0.12.0）的 2 个未完成任务，下载继续"
        assert notice in w.notices.texts() and w.notices.sticky == notice, "it stays after the 15 s message"
        guard.took_over = {"answered": False}                       # an old instance that did not say its version
        assert mw_tasks.TasksMixin._took_over_version() == ""
        no_ver = mw_tasks.RESTORE_TAKEOVER_NOTICE.format(ver=" ", n=3)            # (what the start says then)
        assert no_ver == "已接管另一个 COZONE 的 3 个未完成任务，下载继续"
    finally:
        guard.setParent(None)
        guard.deleteLater()
        close(w)

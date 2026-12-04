"""v0.12 integration, the app side (offscreen, in-process Qt like test_notify_policy.py), offline.

* A1 内核更新: after an install the 「下载内核有新版本」 notice never comes back - also when a routine notice covered it
  (it waited as the notice bar's sticky one): a short notice with its key supersedes it, and its history entry now
  says the update is installed
* A2 本机问题 in the batch notice: a clause of its own, no 「查看失败的订阅」 and no balloon for it; the button and
  只看失败 list the real failures only; the tray's own update still ends with exactly one balloon
* A3 a platform whose saved login changed (登录管理, 登录并重试, a picked cookies.txt) forgets its 需要登录 /
  登录即将过期 reminders: fixed and broken again the same day pops at once; nothing changed - once a day as before;
  (review) the same login written again (yt-dlp saves the B站 cookies.txt back after every run) is no change
* A6 ``_refresh_spec`` (the scheduler thread also calls it for tasks waiting at a network gate) calls nothing of Qt,
  is cheap and runs while the GUI thread edits the settings and the subscriptions
* A8 (review gaps) a hold of a platform whose subscriptions all have 通知 off pops no balloon; batch notices with
  news are never merged in the history
"""
from __future__ import annotations

import http.cookiejar
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from cozone.core import cookies as CK
from cozone.core import login_guard
from cozone.core import notify_policy as NP
from cozone.core import settings as settings_mod
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.scheduler import DONE, FAILED, NEED_LOGIN, QUEUED, RUNNING
from cozone.core.settings import Settings, login_cookie_file
from cozone.gui import cookie_dialog, mw_dialogs, mw_tasks, mw_tray, update_dialog
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui import subscriptions_dialog as SD
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

IG = "https://www.instagram.com/nasa/"
TT = "https://www.tiktok.com/@scout2015"
TH = "https://www.threads.com/@zuck"
DY = "https://www.douyin.com/user/MS4wLjABAAAAinteg"
BASE = time.mktime((2026, 11, 3, 8, 0, 0, 0, 0, -1))          # a local 08:00
HOUR = 3600.0
UPDATE_INFO = {"gallery_dl": {"current": "1.29.0", "latest": "1.30.1", "update_available": True}}


class Clock:
    def __init__(self, t: float = BASE):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
def win(app, fresh_appdata, og_tmp, clock):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.health_probe = False
    s.tray_notify = True
    w = MainWindow(s)
    w._set_paused(True)                      # never actually download
    w._clock = clock
    w.notices.clock = clock
    balloons: list = []

    def balloon(title, text, force=False):    # like _tray_message: a new balloon forgets the old route
        w._tray_route = None
        balloons.append((title, text))

    w._tray_message = balloon
    w.balloons = balloons
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _finish(w, st, status, clock, ok=0, fail=0, kind=""):
    st.status, st.ok, st.fail, st.error_kind, st.ended = status, ok, fail, kind, clock.t
    st.message = "需要登录" if status == NEED_LOGIN else (kind or "")
    w.bridge.changed.emit(st)
    QApplication.processEvents()


def _queue(w, subs, **kw) -> dict:
    """One automatic batch; its tasks by url (only the ones this batch added)."""
    before = set(w.sched.tasks)
    w.update_subscriptions(subs, auto=True, **kw)
    return {t.spec.url: t for i, t in w.sched.tasks.items() if i not in before}


def _clear(w) -> None:
    for i in list(w.sched.tasks):
        w.sched.remove(i)


def _jpg(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff\xe0jpg")
    return str(path)


def _export(platform: str, name: str = "sessionid") -> None:
    """The login window's export (cookies/<platform>.txt, Netscape); the values are dummies."""
    login_cookie_file(platform).write_text(
        f"# Netscape HTTP Cookie File\n.{platform}.com\tTRUE\t/\tTRUE\t1893456000\t{name}\tx\n", "utf-8")


def _dialog(action=None, result: int = 0):
    """A modal dialog double (登录管理 / Cookie 状态 / 登录窗口): ``exec`` does what the user did there."""
    class Fake:
        def __init__(self, *a, **kw):
            self.s = next((x for x in a if isinstance(x, Settings)), kw.get("settings"))

        def exec(self):
            if action is not None:
                action(self.s)
            return result

        def deleteLater(self):  # noqa: N802
            pass
    return Fake


# ====================================================================== A1: the update notice after an install
class _FakeUpdateDialog:
    changed = True

    def __init__(self, parent=None):
        pass

    def exec(self):
        return 0

    def deleteLater(self):  # noqa: N802
        pass


def _update_available(w) -> None:
    w.bridge.update_info.emit(UPDATE_INFO)
    QApplication.processEvents()
    assert w._update_badge and w.notices.current.startswith(mw_dialogs.UPDATE_HINT)


def test_an_installed_update_drops_its_notice_also_when_a_routine_one_covers_it(win, monkeypatch):
    w = win
    monkeypatch.setattr(update_dialog, "UpdateDialog", _FakeUpdateDialog)
    _update_available(w)
    # a routine persistent notice covers it for a while: the update notice waits as the bar's sticky one
    w.notify("订阅自动更新：已加入 2 个任务", key=MS.QUEUED_KEY)
    assert w.notices.current.startswith("订阅自动更新") and w.notices.sticky.startswith(mw_dialogs.UPDATE_HINT)
    w._open_update_dialog()
    assert w._update_badge is False
    assert w.notices.current == mw_dialogs.UPDATE_DONE and w.notices.sticky == ""
    w.notices._expire()                                       # (its timeout)
    assert w.notices.current == "" and w.notices.isHidden(), "v0.12 G4: it came back 15 s after the install"
    entries = [h for h in w.notices.history if h.key == mw_tray.UPDATE_KEY]
    assert len(entries) == 1 and entries[0][2] == mw_dialogs.UPDATE_DONE, "the history says it is done"
    assert not any("×" in line for line in w.notices.history_lines())


@pytest.mark.parametrize("covered", [False, True])
def test_the_schedulers_own_engine_update_drops_the_update_notice_and_badge(win, covered):
    """(final review scheduler-4) 平台多次失败 -> the scheduler updates the engines itself
    (``_auto_update_and_requeue``): the 「下载内核有新版本」 notice and the badge no longer apply - also when the
    notice waits underneath an important one (a full disk), from where it used to come back once that was over."""
    from cozone.core import scheduler as S

    w = win
    _update_available(w)
    if covered:
        w._on_local_problem("disk", S.DISK_BLIND_NOTICE)
        assert w.notices.held_keys == [mw_tray.UPDATE_KEY]
    w.sched.apply_updates = lambda: {"gallery_dl": {"status": "updated", "version": "9.9.9"}, "error": None}
    w.sched._auto_update_and_requeue("bilibili", [])
    QApplication.processEvents()
    assert w._update_badge is False and w.notices.held_keys == []
    if covered:
        w._on_local_over("disk", "back")
    w.notices._expire()
    if w.notices._timer.isActive():
        w.notices._timer.stop()
    w.notices._expire()
    assert not w.notices.current.startswith(mw_dialogs.UPDATE_HINT) and w.notices.sticky == ""
    assert [h[2] for h in w.notices.history if h.key == mw_tray.UPDATE_KEY] == [mw_dialogs.UPDATE_DONE]
    # nothing installed (up to date / busy): the notice stays
    _update_available(w)
    w.sched.apply_updates = lambda: {"gallery_dl": {"status": "up_to_date"}, "error": None}
    w.sched._auto_update_and_requeue("bilibili", [])
    QApplication.processEvents()
    assert w._update_badge and w.notices.current.startswith(mw_dialogs.UPDATE_HINT)


def test_the_schedulers_partial_engine_update_keeps_the_notice_of_what_it_could_not_install(win, monkeypatch):
    """(final review regr2 scheduler-4) The automatic update after 平台多次失败 installed gallery-dl, yt-dlp failed:
    the badge and a 「有新版本」 notice naming yt-dlp stay (both went, and nothing said an update was still due until
    the next daily check); once nothing is left the badge and the notice go as before."""
    from cozone.core import updater

    w = win
    info = {"gallery_dl": {"current": "1.29.0", "latest": "9.9.9", "update_available": True},
            "yt_dlp": {"current": "2024.1.1", "latest": "2099.1.1", "update_available": True}}
    w.bridge.update_info.emit(info)
    QApplication.processEvents()
    assert w._update_badge and "yt-dlp 2099.1.1" in w.notices.current
    active = {"gallery_dl": ("9.9.9", updater.UPDATED), "yt_dlp": ("2024.1.1", updater.BUILTIN)}
    monkeypatch.setattr(updater, "active_versions", lambda: dict(active))
    w.sched.apply_updates = lambda: {"gallery_dl": {"status": "updated", "version": "9.9.9"},
                                     "yt_dlp": {"status": "failed", "error": "boom"}, "error": "yt_dlp: boom"}
    w.sched._auto_update_and_requeue("bilibili", [])
    QApplication.processEvents()
    # (final review regr3 ui-8) the notice names what was installed and replaces the 「有新版本」 entry: no 「×2」
    assert w._update_badge
    assert w.notices.current == "已更新 gallery-dl 9.9.9；" + mw_dialogs.UPDATE_HINT + "（yt-dlp 2099.1.1）"
    lines = [x for x in w.notices.history_lines() if mw_dialogs.UPDATE_HINT in x]
    assert len(lines) == 1 and " ×" not in lines[0], w.notices.history_lines()
    assert info["gallery_dl"]["update_available"], "(what the check delivered is not changed)"
    active["yt_dlp"] = ("2099.1.1", updater.UPDATED)             # the next one installs the rest
    w.sched.apply_updates = lambda: {"yt_dlp": {"status": "updated", "version": "2099.1.1"}, "error": None}
    w.sched._auto_update_and_requeue("bilibili", [])
    QApplication.processEvents()
    assert w._update_badge is False and w.notices.current == mw_dialogs.UPDATE_DONE


def test_an_installed_update_drops_the_shown_notice_and_a_closed_dialog_keeps_it(win, monkeypatch):
    w = win
    monkeypatch.setattr(update_dialog, "UpdateDialog", _FakeUpdateDialog)
    _update_available(w)
    monkeypatch.setattr(_FakeUpdateDialog, "changed", False)  # closed without installing anything
    w._open_update_dialog()
    assert w._update_badge and w.notices.current.startswith(mw_dialogs.UPDATE_HINT)
    monkeypatch.setattr(_FakeUpdateDialog, "changed", True)
    w._open_update_dialog()
    assert not w._update_badge and w.notices.current == mw_dialogs.UPDATE_DONE
    w.notices._expire()
    assert w.notices.current == ""
    # a later check that finds another new version: the notice is back (same history entry), counted anew after the
    # 「已更换版本」 that ended the earlier ones (integration: it read ×3 for a notice shown twice)
    _update_available(w)
    assert w.notices.count_of(mw_tray.UPDATE_KEY) == 1
    assert [h[2] for h in w.notices.history if h.key == mw_tray.UPDATE_KEY] == [w.notices.current]
    assert not any("×" in line for line in w.notices.history_lines())
    _update_available(w)
    assert w.notices.count_of(mw_tray.UPDATE_KEY) == 2 and w.notices.history_lines()[0].endswith("×2")


# ====================================================================== A2: this machine's problem in the batch notice
def test_a_local_problem_is_counted_apart_from_the_failures(win, clock):
    """Two subscriptions fail, one stops because of this machine: the notice counts it on its own; 「查看失败的订阅」
    opens 只看失败 on the two real failures; the balloon counts the real failures only."""
    w = win
    for u in (IG, TT, TH):
        w.subs.add(u)
    t = _queue(w, list(w.subs.items))
    _finish(w, t[IG], FAILED, clock, kind="rate_limited")
    _finish(w, t[TT], FAILED, clock, kind="local")
    _finish(w, t[TH], FAILED, clock, kind="transient")
    parts = "限流 1、其它 1"
    text = MS.AUTO_DONE.format(subs=3, files=0) + MS.AUTO_FAILED.format(n=2, parts=parts) + MS.AUTO_LOCAL.format(n=1)
    assert text.endswith("；2 个订阅失败（限流 1、其它 1）；1 个订阅因本机问题没有完成")
    assert w.notices.texts()[-1] == text and w.notices.current == text and w.notices.level == "warn"
    assert w.notices.action_labels == [MS.ACTION_FAILED]
    assert w.balloons == [(MS.AUTO_FAIL_TITLE, MS.AUTO_FAIL_BALLOON.format(subs=3, n=2, parts=parts, new=""))]
    assert w._tray_route == MS.TRAY_ROUTE_SUBS_FAILED
    # the button and 只看失败 agree with the notice: the local one is no failure
    assert w.notices.trigger_action(0)
    dlg = w._subs_dlg
    assert dlg is not None and dlg.cb_failed.isChecked()
    assert {s.url for s in dlg.visible_subscriptions()} == {IG, TH}
    assert dlg.status.text() == "失败的订阅：2 / 3"
    assert dlg.table.item(dlg.row_of(w.subs.find(TT)), SD.COL_NEW).text() == SD.LOCAL_OUTCOME
    assert "本机问题" in dlg.cb_failed.toolTip()
    dlg.close()
    QApplication.processEvents()


def test_a_batch_whose_only_problem_is_local(win, clock):
    w = win
    for u in (IG, TT):
        w.subs.add(u)
    t = _queue(w, list(w.subs.items))
    _finish(w, t[IG], FAILED, clock, kind="local")
    _finish(w, t[TT], DONE, clock)
    text = MS.AUTO_DONE.format(subs=2, files=0) + MS.AUTO_LOCAL.format(n=1)
    assert w.notices.current == text and w.notices.level == "warn"
    assert w.notices.action_labels == [] and w.balloons == [], "no 「查看失败的订阅」, no balloon (local:… tells it)"
    assert not any("失败" in x for x in w.notices.texts()), w.notices.texts()
    # news and a local problem: 「查看新内容」 only; the balloon is the news one
    _clear(w)
    clock.t += HOUR
    t = _queue(w, list(w.subs.items))
    w._on_file_saved(t[TT], "ok", _jpg(Path(w.s.out_dir) / "tiktok" / "scout2015" / "20260101_V1_1.jpg"))
    _finish(w, t[TT], DONE, clock, ok=1)
    _finish(w, t[IG], FAILED, clock, kind="local")
    news = MS.AUTO_DONE_NEW.format(subs=2, files=1, works=1) + MS.AUTO_LOCAL.format(n=1)
    assert w.notices.current == news and w.notices.action_labels == [MS.ACTION_NEW]
    assert [b[0] for b in w.balloons] == [MS.AUTO_NEW_TITLE] and w._tray_route == MS.TRAY_ROUTE_NEW
    # the tray's own update: exactly one balloon, the local clause in it, nothing that opens 只看失败
    _clear(w)
    w.balloons.clear()
    w._update_all_from_tray()
    tasks = {x.spec.url: x for x in w.sched.tasks.values()}
    _finish(w, tasks[IG], FAILED, clock, kind="local")
    _finish(w, tasks[TT], DONE, clock)
    assert w.balloons == [("COZONE", text)] and w._tray_route is None


# ====================================================================== A3: a changed login forgets its reminders
def test_a_login_fixed_and_broken_again_the_same_day_pops_at_once(win, clock, monkeypatch):
    w = win
    sub, _ = w.subs.add(TH)
    monkeypatch.setattr(MS, "sub_backoff_active", lambda s, now=None: False)     # (a batch every hour)

    def need_login() -> list:
        before = len(w.balloons)
        t = _queue(w, [sub])[TH]
        _finish(w, t, NEED_LOGIN, clock, kind="need_login")
        w.sched.remove(t.id)
        clock.t += HOUR
        return [b[0] for b in w.balloons[before:]]

    assert need_login() == ["订阅"], "the first 需要登录 pops at once"
    assert need_login() == [], "unsolved, the same day: no balloon (G4)"
    monkeypatch.setattr(mw_dialogs, "LoginManager", _dialog())                  # opened, nothing changed
    w._open_login_manager()
    assert need_login() == []
    # logged in again there (the export is written), then the login breaks again the same day: at once
    monkeypatch.setattr(mw_dialogs, "LoginManager", _dialog(lambda s: _export("threads")))
    w._open_login_manager()
    assert "login:threads" not in w._notify_policy().state
    assert need_login() == ["订阅"]
    assert need_login() == []
    # 退出登录 (the export removed) is a change too
    monkeypatch.setattr(mw_dialogs, "LoginManager", _dialog(lambda s: login_cookie_file("threads").unlink()))
    w._open_login_manager()
    assert need_login() == ["订阅"]
    # 登录并重试 of a task (mw_tasks) ends in the same check
    monkeypatch.setattr(mw_tasks, "LoginBrowser", _dialog(lambda s: _export("threads", "sessionid2"), result=1))
    w._login_and_retry("threads", [])
    assert need_login() == ["订阅"]
    assert NP.day_of(clock.t) == NP.day_of(BASE), "(all on one day)"


def test_only_the_platform_whose_login_changed_forgets_its_reminders(win, og_tmp, monkeypatch):
    w = win
    pol = w._notify_policy()
    for k in ("login:douyin", "expiry:douyin", "login:bilibili", "expiry:bilibili", "local:disk"):
        pol.mark(k, "soon:1" if k.startswith("expiry:") else "")
    picked = og_tmp / "my_cookies.txt"
    picked.write_text("# Netscape HTTP Cookie File\n", "utf-8")

    def pick(s):                             # the lite build's 「设置 Cookie」: a cookies.txt the user picked
        s.cookies["douyin"] = {"mode": "file", "file": str(picked), "browser": ""}

    monkeypatch.setattr(mw_dialogs, "LoginManager", _dialog(pick))
    w._open_login_manager()
    assert set(pol.state) == {"login:bilibili", "expiry:bilibili", "local:disk"}
    assert set(NP.NotifyPolicy.load().state) == set(pol.state), "saved"
    # the picked file exported again (Cookie 状态 ends in the same check); nothing else changed
    pol.mark("login:douyin")
    picked.write_text("# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t1893456000\tsessionid\tx\n", "utf-8")
    monkeypatch.setattr(cookie_dialog, "CookieStatusDialog", _dialog())
    w._open_cookie_status()
    assert "login:douyin" not in pol.state and "login:bilibili" in pol.state
    pol.mark("login:douyin")
    w._open_cookie_status()
    assert "login:douyin" in pol.state, "nothing changed: the reminder state stays"


def test_the_same_login_written_again_keeps_its_reminders(win, monkeypatch):
    """(review) yt-dlp saves the B站 cookies.txt back after every logged-in run (its own header, its fingerprint
    cookies added, a new time): the same login, so a dialog closed after it forgets nothing.  Another session of the
    same length, a new save of the login window and another cookie choice are changes; a file that cannot be read
    right now is none."""
    jar_mod = pytest.importorskip("yt_dlp.cookies")
    w = win
    pol = w._notify_policy()
    f = login_cookie_file("bilibili")
    stamp = [int(time.time())]

    def write(text: str) -> None:
        f.write_text(text, "utf-8")
        stamp[0] += 5                                        # a new time, whatever the file system's resolution
        os.utime(f, (stamp[0], stamp[0]))

    def told() -> None:
        pol.mark("login:bilibili")
        pol.mark("expiry:bilibili", "soon:1893456000")

    def forgotten() -> bool:
        w._refresh_queued_specs()
        return "login:bilibili" not in pol.state and "expiry:bilibili" not in pol.state

    write("# Netscape HTTP Cookie File\n#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t1893456000\tSESSDATA\taaaa1111\n"
          ".bilibili.com\tTRUE\t/\tFALSE\t1893456000\tbili_jct\tcsrf\n")
    w._refresh_queued_specs()
    told()
    # what yt-dlp does at the end of a B站 task (YoutubeDL.close -> save_cookies), with its own cookie jar
    before = f.read_bytes()
    jar = jar_mod.YoutubeDLCookieJar(str(f))
    jar.load(ignore_discard=True, ignore_expires=True)
    for name, value, domain in (("buvid3", "fp", ".bilibili.com"), ("SESSDATA", "intl", ".bilibili.tv")):
        jar.set_cookie(http.cookiejar.Cookie(0, name, value, None, False, domain, True, True, "/", True, False, None,
                                             False, None, None, {}))       # (another site's cookie of that name)
    jar.save()
    write(f.read_text("utf-8"))
    assert f.read_bytes() != before and b"buvid3" in f.read_bytes() and b".bilibili.tv" in f.read_bytes()
    assert not forgotten(), "the same login saved back by yt-dlp is no change"
    # logged in again: another session of the same length (same size)
    size = f.stat().st_size
    write(f.read_text("utf-8").replace("aaaa1111", "bbbb2222"))
    assert f.stat().st_size == size
    assert forgotten(), "a new session"
    told()
    assert not forgotten(), "(nothing changed since)"
    CK.write_login_meta("bilibili", replace=True, saved_at=1793500000.0)
    assert forgotten(), "the login window saved the login again"
    # a file that cannot be read right now is no change; read again later, its new session is one
    told()
    real = mw_dialogs.session_digest

    def unreadable(path, platform):
        raise PermissionError(13, "locked", str(path))

    monkeypatch.setattr(mw_dialogs, "session_digest", unreadable)
    write(f.read_text("utf-8").replace("bbbb2222", "cccc3333"))
    assert not forgotten()
    monkeypatch.setattr(mw_dialogs, "session_digest", real)
    assert forgotten()
    # 设置: B站 sends no cookies any more (the export itself is unchanged)
    told()
    w.s.cookies["bilibili"] = {"mode": "none", "file": "", "browser": ""}
    assert forgotten(), "another cookie choice"


# ====================================================================== (review) 修改链接's folder rename
def test_the_relink_folder_rename_takes_the_cached_thumbnails_along(win, monkeypatch):
    """The folder rename of 修改链接 moves the cached thumbnails like 「文件夹改名…」 of 已下载内容 does - also when the
    link spells the @name in another case than the folder the library stored; a refused rename moves none."""
    from cozone.core import relocate
    from cozone.gui import thumbs as T

    w = win
    out = Path(w.s.out_dir)
    old = [_jpg(out / "x" / "OldName" / f"2026010{i}_18000000000000000{i}_1.jpg") for i in (1, 2)]
    for p in old:
        assert w.library.add_file(p, root=str(out)) is not None
        T.cache_path(p).write_bytes(b"thumbnail")
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: True)
    sub, _ = w.subs.add("https://x.com/oldname")                 # (the link in lower case)
    # refused (e.g. an X task runs): the folder and its thumbnails stay
    real = relocate.rename_folder
    monkeypatch.setattr(relocate, "rename_folder", lambda *a, **kw: (False, "有任务正在下载"))
    status = w._offer_folder_rename("x", "oldname", "NewName")
    assert "文件夹没有改名" in status and all(T.cache_path(p).is_file() for p in old), status
    monkeypatch.setattr(relocate, "rename_folder", real)
    status = w._relink_subscription(sub, "https://x.com/NewName")
    new = [str(out / "x" / "NewName" / Path(p).name) for p in old]
    assert "改名为「NewName」" in status and all(Path(p).is_file() for p in new), status
    assert [T.cache_path(p).is_file() for p in new] == [True, True], "the thumbnails follow the folder"
    assert not any(T.cache_path(p).exists() for p in old)


# ====================================================================== A6: _refresh_spec off the GUI thread
def _qt_call(fn) -> bool:
    owner = getattr(fn, "__self__", None)
    cls = owner if isinstance(owner, type) else type(owner)
    return isinstance(owner, QObject) or str(getattr(cls, "__module__", "") or "").startswith(("PySide6", "shiboken"))


def test_refresh_spec_from_the_scheduler_thread_calls_nothing_of_qt(win, og_tmp, monkeypatch):
    w = win
    proxy = {"on": False}
    monkeypatch.setattr(settings_mod, "system_proxy", lambda: "http://127.0.0.1:7890" if proxy["on"] else None)
    cookie = og_tmp / "c.txt"
    cookie.write_text("# Netscape HTTP Cookie File\n", "utf-8")
    spec = TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile", out_dir="old",
                    options=TaskOptions())
    qt_calls: list = []
    errors: list = []
    runs = [0]
    stop = threading.Event()

    def prof(frame, event, arg):
        if event == "c_call" and _qt_call(arg):
            qt_calls.append(getattr(arg, "__qualname__", repr(arg)))

    def scheduler_thread():
        sys.setprofile(prof)
        try:
            while not stop.is_set() or runs[0] < 20:
                w._refresh_spec(spec)
                runs[0] += 1
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))
        finally:
            sys.setprofile(None)

    th = threading.Thread(target=scheduler_thread, name="fake-scheduler", daemon=True)
    th.start()
    # meanwhile the GUI thread changes what it reads: the proxy policy and the system proxy, the cookie choice, the
    # subscriptions (画质上限 override lookup) and the settings dialog's numbers
    for i in range(40):
        proxy["on"] = bool(i % 2)
        w.s.proxy_policy = dict(w.s.proxy_policy, weibo="direct" if i % 3 == 0 else "global")
        w.s.cookies["weibo"] = {"mode": "file" if i % 2 else "auto", "file": str(cookie), "browser": ""}
        sub, _ = w.subs.add(f"https://weibo.com/u/{100 + i}")
        if i % 2:
            w.subs.remove([sub.key])
        w.s.min_free_gb = 1.0 + i % 3
        QApplication.processEvents()
    stop.set()
    th.join(20)
    assert not th.is_alive() and errors == [] and runs[0] >= 20
    assert qt_calls == [], qt_calls[:5]
    # cheap: a few stat calls and one registry read at most
    t0 = time.perf_counter()
    for _ in range(100):
        w._refresh_spec(spec)
    per = (time.perf_counter() - t0) / 100
    assert per < 0.05, f"{per * 1000:.1f} ms per refresh"
    assert spec.out_dir == w.s.out_dir and spec.proxy == w.s.proxy_for("weibo")
    assert spec.cookies == w.s.cookie_spec("weibo") and spec.options.min_free_mb == int(w.s.reserve_gb() * 1024)


# ====================================================================== final review: folders v0.11 left
def test_folder_owners_record_only_the_accounts_a_subscription_names_for_sure(win):
    """(downloads-2 / upgrade-3) 「文件夹改名…」 of a folder without ``.og_account``: the accounts recorded before the
    rename and the subscriptions whose automatic names follow it."""
    w = win
    out = Path(w.s.out_dir)

    def named(url: str, name: str, auto: bool = True):
        sub, _ = w.subs.add(url)
        sub.name, sub.name_auto = name, auto
        return sub

    bl = named("https://space.bilibili.com/528182630", "叨叨冯聊音乐")
    ls = named("https://space.bilibili.com/528182630/lists/111?type=season", "叨叨冯聊音乐 / 合集_A")
    wn = named("https://weibo.com/n/人民日报", "人民日报")                       # (a link without the uid)
    named("https://www.douyin.com/collection/7300", "某作者 / 某合集")
    named("https://www.douyin.com/user/MS4wLjABAAAAidfolder", "我起的名字", auto=False)
    keys, follow = w._folder_owners("bilibili", str(out / "bilibili" / "叨叨冯聊音乐"))
    assert keys == ["bilibili:528182630"] and follow is not None
    follow(str(out / "bilibili" / "叨叨冯"))
    assert (bl.name, ls.name) == ("叨叨冯", "叨叨冯 / 合集_A") and bl.name_auto and ls.name_auto
    # a B站 list folder: its v0.11 name may be another list's -- no list id, but the name follows
    keys, follow = w._folder_owners("bilibili", str(out / "bilibili" / "叨叨冯" / "合集_A"))
    assert keys == [] and follow is not None
    follow(str(out / "bilibili" / "叨叨冯" / "我的合集"))
    assert ls.name == "叨叨冯 / 我的合集"
    # ... nor from its 「新」 posts in the library (final review folders-1): v0.11 keyed every list of one UP主 alike,
    # so the 「新」 posts of a list removed since (or one 修改链接 left) went to the list subscribed later - recording
    # its id here handed this folder to that other list.  Its name follows only when its automatic name names it
    p = _jpg(out / "bilibili" / "叨叨冯" / "列表_B" / "20260101_BV1xx411c7aa_1.jpg")
    assert w.library.add_file(p, root=str(out), new=True, src=ls.key) is not None
    assert w.library.sources_in(str(Path(p).parent)) == [ls.key]
    assert w._folder_owners("bilibili", str(Path(p).parent)) == ([], None)
    # 微博 /n/<name> names no uid (the name follows); an 抖音 合集 its mix id; a folder named after the account id
    keys, follow = w._folder_owners("weibo", str(out / "weibo" / "人民日报"))
    assert keys == [] and follow is not None and wn.name == "人民日报"
    assert w._folder_owners("douyin", str(out / "douyin" / "某作者" / "某合集"))[0] == ["douyin:list:7300"]
    assert w._folder_owners("douyin", str(out / "douyin" / "MS4wLjABAAAAidfolder")) == \
        (["douyin:MS4wLjABAAAAidfolder"], None)
    assert w._folder_owners("bilibili", str(out / "bilibili" / "别人")) == ([], None)


def test_a_task_without_its_subscriptions_folder_hint_gets_it_before_it_runs(win):
    """(upgrade-2) A task v0.11 left in tasks.json (no ``folder_hint``), its 重试 and a pasted subscribed link: the
    spec takes the subscription's automatic name when it is refreshed (restore / start / retry); a typed name gives
    none and a hint the task has stays."""
    w = win
    sub, _ = w.subs.add("https://weibo.com/u/2803301701")
    sub.name, sub.name_auto = "人民日报", True
    spec = TaskSpec.from_dict({"url": "https://weibo.com/u/2803301701", "platform": "weibo", "kind": "profile",
                               "out_dir": "old"})                # (a v0.11 task dict: no folder_hint)
    assert spec.folder_hint == ""
    w._refresh_spec(spec)
    assert spec.folder_hint == "人民日报"
    other = TaskSpec(url="https://weibo.com/u/2803301701", platform="weibo", kind="profile", out_dir="o",
                     folder_hint="旧的名字")
    w._refresh_spec(other)
    assert other.folder_hint == "旧的名字"
    sub.name_auto = False
    typed = TaskSpec(url="https://weibo.com/u/2803301701", platform="weibo", kind="profile", out_dir="o")
    w._refresh_spec(typed)
    assert typed.folder_hint == ""


def test_texts_say_what_pause_and_the_interval_switch_do_and_back_notices_merge(win):
    """(final review ux-11) The 订阅自动更新间隔 tooltip names paused subscriptions, the own 检查周期 and the master
    switch (it said 「相当于点「全部更新」」); paused subscriptions are left out of 「全部更新」 too (the tips said a
    manual update works); the 「…恢复了」 notices of this machine's problems are one history entry (×N)."""
    from cozone.gui.settings_dialog import SettingsDialog

    w = win
    dlg = SettingsDialog(w.s, w)
    tip = dlg.sub_auto_hours.toolTip()
    assert "暂停的订阅跳过" in tip and "独立周期" in tip and "0 时全部关闭" in tip and "相当于点「全部更新」" not in tip
    dlg.deleteLater()
    sub, _ = w.subs.add(IG)
    sub.paused = True
    for text in (SD.PAUSED_TIP, w._sub_schedule(sub)[1]):
        assert "「全部更新」" in text and "手动「更新」照常可用" not in text and "「更新选中」" in text, text
    for _ in range(3):
        w._on_local_over("net", "back")
    assert w.notices.count_of("local-back:net") == 3
    assert sum(1 for x in w.notices.history_lines() if mw_tasks.LOCAL_BACK["net"] in x) == 1


# ====================================================================== A8: review gaps of G4 (R35, R21)
def test_a_hold_pops_no_balloon_when_its_subscriptions_have_notify_off(win, clock):
    w = win
    _export("douyin")                                    # its tasks would carry the login
    dy, _ = w.subs.add(DY)
    ig, _ = w.subs.add(IG)
    w.subs.set_notify([dy.key], False)
    assert login_guard.hold("douyin", "滑块验证", url=DY)
    try:
        t = _queue(w, [dy, ig])
        assert set(t) == {IG}, "the held platform's logged-in subscription is left out"
        _finish(w, t[IG], DONE, clock)
        held = MS.AUTO_HELD.format(n=1, platforms="抖音")
        assert w.notices.texts()[-1] == MS.AUTO_DONE.format(subs=2, files=0) + held
        assert w.balloons == [], "its only subscription wants no balloon"
        # 通知 on: the hold is reminded once, not again the same day
        w.subs.set_notify([dy.key], True)
        for want in (["COZONE"], []):
            _clear(w)
            clock.t += HOUR
            before = len(w.balloons)
            t = _queue(w, [dy, ig])
            _finish(w, t[IG], DONE, clock)
            assert [b[0] for b in w.balloons[before:]] == want
    finally:
        login_guard.release("douyin")


def test_batch_notices_with_news_are_never_merged(win, clock):
    """The same failure batch after batch is one merged entry, but not when the batch also brought news."""
    w = win
    th, _ = w.subs.add(TH)
    ig, _ = w.subs.add(IG)
    for i in range(2):
        t = _queue(w, [th, ig])
        w._on_file_saved(t[TH], "ok", _jpg(Path(w.s.out_dir) / "threads" / "zuck" / f"2026010{i + 1}_P{i}_1.jpg"))
        _finish(w, t[TH], DONE, clock, ok=1)
        _finish(w, t[IG], FAILED, clock, kind="rate_limited")
        _clear(w)
        clock.t += HOUR
    text = MS.AUTO_DONE_NEW.format(subs=2, files=1, works=1) + MS.AUTO_FAILED.format(n=1, parts="限流 1")
    news = [h for h in w.notices.history if h[2] == text]
    assert len(news) == 2 and not any(h.key for h in news), w.notices.texts()
    assert [b[0] for b in w.balloons] == [MS.AUTO_FAIL_TITLE] * 2, "news pop every time (G4 design)"
    # without news the same failure is one merged entry
    for _ in range(2):
        t = _queue(w, [th, ig])
        _finish(w, t[TH], DONE, clock)
        _finish(w, t[IG], FAILED, clock, kind="rate_limited")
        _clear(w)
        clock.t += 2 * HOUR                              # (past IG's back-off)
    same = [h for h in w.notices.history if h[2] == MS.AUTO_DONE.format(subs=2, files=0) + "；1 个订阅失败（限流 1）"]
    assert len(same) == 1 and same[0].key.startswith("auto:same:") and w.notices.count_of(same[0].key) == 2


# ====================================================================== final regression review: 下载目录 changed
def _settings_to(w, monkeypatch, where: dict) -> None:
    """设置 (faked): OK with 下载目录 = ``where["dir"]``."""
    class _Sig:
        def connect(self, *_a, **_k):
            return None

    class _Dlg:
        motion_preferences_changed = _Sig()

        def __init__(self, settings, parent=None):
            self.s = settings

        def exec(self):
            self.s.out_dir = str(where["dir"])
            return 1

        def deleteLater(self):  # noqa: N802
            pass
    monkeypatch.setattr(mw_dialogs, "SettingsDialog", _Dlg)
    monkeypatch.setattr("cozone.gui.app.apply_theme", lambda theme: None)


def test_changing_the_download_dir_back_from_a_test_folder_warns_nothing(win, og_tmp, monkeypatch):
    """(final review ui-1) 清单 §8: 下载目录 -> an empty USB stick (the warning with 「改回原来的下载目录」 is right),
    a test download of a new author there, 下载目录 back to the original place, which holds the library's author
    folders: no 「新的下载目录里没有…」 warning (its button switched back to the stick), and the earlier warning is
    gone (it stayed with a stale button)."""
    w = win
    orig, stick = Path(w.s.out_dir), og_tmp / "stick"
    stick.mkdir()
    for plat, author in (("bilibili", "老番茄"), ("weibo", "人民日报"), ("x", "nasa")):
        assert w.library.add_file(_jpg(orig / plat / author / "20260101_ID1_1.jpg"), root=str(orig)) is not None
    where = {"dir": stick}
    _settings_to(w, monkeypatch, where)
    w._open_settings()
    bar = w.notices
    assert "新的下载目录里没有资料库里的作者文件夹（3 个：" in bar.current and bar.action_labels == [
        mw_dialogs.ACTION_ROOT_BACK]
    assert w.library.add_file(_jpg(stick / "bilibili" / "某UP主" / "20260102_ID2_1.jpg"), root=str(stick))
    where["dir"] = orig
    w._open_settings()
    assert w.s.out_dir == str(orig)
    assert "新的下载目录里没有" not in bar.current + bar.sticky, (bar.current, bar.sticky)
    assert mw_dialogs.ROOT_MOVED_KEY not in [bar._sticky_key] + bar.held_keys
    assert mw_dialogs.ACTION_ROOT_BACK not in bar.action_labels
    # a place that holds none of them still warns - also the folder above the library's (D: for D:/og)
    where["dir"] = og_tmp
    w._open_settings()
    assert "新的下载目录里没有资料库里的作者文件夹" in bar.current


def test_the_download_dir_warning_comes_back_and_going_back_takes_the_started_tasks(win, og_tmp, monkeypatch):
    """(final review folders-3) The warning carries the only 「改回原来的下载目录」: a routine notice (the next
    automatic batch) covers it for a while only - it came back never (a routine key).  A task that started meanwhile
    downloading into the new place used to go on there (the author downloaded again): 改回 stops it and queues it
    again in the original place."""
    w = win
    orig, stick = Path(w.s.out_dir), og_tmp / "stick"
    stick.mkdir()
    assert w.library.add_file(_jpg(orig / "bilibili" / "老番茄" / "20260101_ID1_1.jpg"), root=str(orig)) is not None
    _settings_to(w, monkeypatch, {"dir": stick})
    w._open_settings()
    bar = w.notices
    warning = bar.current
    assert warning.startswith("下载目录：新的下载目录里没有") and bar.sticky == warning
    w.notify("订阅自动更新：已加入 1 个任务", key=MS.QUEUED_KEY)       # (routine, persistent)
    assert bar.current.startswith("订阅自动更新") and bar.sticky == warning
    bar._timer.stop()
    bar._expire()                                                     # (its 15 s over the important one)
    assert bar.current == warning and bar.action_labels == [mw_dialogs.ACTION_ROOT_BACK]
    st = w.sched.add(TaskSpec(url="https://weibo.com/u/2803301701", platform="weibo", kind="profile",
                              out_dir=str(stick)))
    st.status = RUNNING                                               # started before the click
    assert bar.trigger_action(0)
    assert w.s.out_dir == str(orig)
    assert bar.current == mw_dialogs.ROOT_BACK_DONE.format(path=str(orig)) + mw_dialogs.ROOT_BACK_RUNNING.format(n=1)
    assert st.pausing, "its worker is stopped"
    w.sched._finish(st, [], False)                                    # (the worker ended: PAUSED)
    QApplication.processEvents()
    assert st.status == QUEUED and st.spec.out_dir == str(orig), (st.status, st.spec.out_dir)


def test_the_download_dir_warning_comes_back_for_a_stick_used_once_before(win, og_tmp, monkeypatch):
    """(final review regr2 folders-3) 清单 §8 from its second item on: 下载目录 -> the USB stick (warned), one author
    downloaded onto it, back to the real place (silent: it holds the library) and to the stick again - silent for good
    once any post of the library was there, while every other author would be downloaded anew onto the stick.  Only a
    place that holds most of the library (as many posts as the authors missing there, or more) is silent."""
    w = win
    orig, stick = Path(w.s.out_dir), og_tmp / "stick"
    stick.mkdir()
    for plat, author in (("bilibili", "老番茄"), ("weibo", "人民日报"), ("x", "nasa")):
        for i in range(3):
            assert w.library.add_file(_jpg(orig / plat / author / f"2026010{i + 1}_ID{i}_1.jpg"), root=str(orig))
    where = {"dir": stick}
    _settings_to(w, monkeypatch, where)
    bar = w.notices
    w._open_settings()
    assert bar.action_labels == [mw_dialogs.ACTION_ROOT_BACK]
    for i in range(2):                                                # one author downloaded onto the stick
        assert w.library.add_file(_jpg(stick / "bilibili" / "某UP主" / f"2026020{i + 1}_S{i}_1.jpg"), root=str(stick))
    where["dir"] = orig
    w._open_settings()
    assert "新的下载目录里没有" not in bar.current + bar.sticky and mw_dialogs.ACTION_ROOT_BACK not in bar.action_labels
    where["dir"] = stick
    w._open_settings()
    assert "新的下载目录里没有资料库里的作者文件夹（3 个：" in bar.current, bar.current
    assert bar.action_labels == [mw_dialogs.ACTION_ROOT_BACK]


def test_a_relink_marks_the_old_folder_only_when_the_old_link_names_the_id(win, monkeypatch):
    """(final review regr2 folders-1) 修改链接… records the old account in its v0.11 folders only when the old link
    names its id for sure: 微博 /n/<name> -> /u/<uid> may well be the same account (the engine finds it by the uid it
    resolves), so that folder stays unmarked and the automatic name still leads there; from one uid to another the old
    uid is recorded (the folder of its 「新」 posts, which is the one its automatic name names)."""
    from cozone.engines import accounts

    w = win
    out = Path(w.s.out_dir)
    sub, _ = w.subs.add("https://weibo.com/n/人民日报")
    sub.name, sub.name_auto = "人民日报", True
    folder = out / "weibo" / "人民日报"
    assert w.library.add_file(_jpg(folder / "20260101_ID1_1.jpg"), root=str(out)) is not None
    w.library.mark_new(w.library.item_ids(), src=sub.key)
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: True)
    w._relink_subscription(sub, "https://weibo.com/u/2803301701")
    assert sub.ident == "2803301701" and accounts.folder_keys(folder) == frozenset()
    w._relink_subscription(sub, "https://weibo.com/u/1111111111")
    assert sub.ident == "1111111111" and accounts.folder_keys(folder) == {"weibo:2803301701"}


def test_going_back_takes_the_warnings_history_entry_without_a_count(win, og_tmp, monkeypatch):
    """(final review regr2 folders-6) 「改回原来的下载目录」: its result takes the warning's history entry (one
    problem, one entry, like 「下载内核已更换版本」) - it read 「下载目录已改回「…」 ×2」; a later warning counts
    from 1 again."""
    w = win
    orig, stick = Path(w.s.out_dir), og_tmp / "stick"
    stick.mkdir()
    assert w.library.add_file(_jpg(orig / "bilibili" / "老番茄" / "20260101_ID1_1.jpg"), root=str(orig)) is not None
    _settings_to(w, monkeypatch, {"dir": stick})
    w._open_settings()
    bar = w.notices
    assert bar.trigger_action(0) and w.s.out_dir == str(orig)
    assert bar.history_lines()[0].endswith(mw_dialogs.ROOT_BACK_DONE.format(path=str(orig))), bar.history_lines()
    assert not any(" ×" in line for line in bar.history_lines())
    w._open_settings()                                                # to the stick again: warned, counted anew
    assert bar.current.startswith("下载目录：新的下载目录里没有") and bar.count_of(mw_dialogs.ROOT_MOVED_KEY) == 1
    assert not any(" ×" in line for line in bar.history_lines())

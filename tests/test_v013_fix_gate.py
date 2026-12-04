"""v0.13 final review, the first-login gate of 抖音 / 小红书 (unattended-1 … unattended-5, ux_docs-4, ux_docs-6, the
gate's task note) on the offscreen MainWindow of test_first_login_gate (a real Scheduler whose worker start is only
recorded; temporary APPDATA, test-only fake cookies, no network).

* unattended-1: tasks that failed anonymously before the save and are parked by the scheduler's automatic extractor
  update (平台多次失败) wait - while the notice waits (its note, counted), or after 「先暂停这些订阅」 (with their
  subscriptions) - instead of starting with the 小号 once the update re-queues them; one parked at the exit waits
  after the restart too.
* unattended-2: the 订阅 window's 「全部更新」 waits for the choice like the tray's update, and says so.
* unattended-3: a gate whose login is gone at the next start ends - its tasks go on without a login.
* unattended-4: the notice's estimate scans the platform folder once, not once per subscription.
* unattended-5: an unattended start's restore line names the tasks the gate holds again.
* ux_docs-4: 「先暂停这些订阅」 when every counted subscription was paused by hand says so.
* ux_docs-6: the paused tasks come before the estimate in the notice.
* gate-note: the tasks of a notice without subscriptions name its only button.

v0.13 regression check:

* r_gate-1: 「重试失败」 holds the 抖音 / 小红书 tasks that ran without the login - for the notice (counted), or with
  their paused subscriptions - and retries the rest (one that ran with the login too).
* r_gate-2: a parked task the gate holds is an ordinary task again (its retries; after a restart too).
* r_gate-3: a bulk update for a gate with nothing left to choose for ends the gate and queues the subscriptions.
* r_gate-4: an unattended start's line names the tasks held with their paused subscriptions (all of them too).
* r_gate-5: a visible start whose gate ended (login gone) keeps the queue paused; its line promises no 「不带登录」.
* r_gate-6: the notice changes form (two buttons -> one) when the subscriptions it counted were deleted.

v0.13 light check:

* l_lib_gate-2: a visible start whose gate ended (login gone) counts the gate's tasks in the sticky hint, also next to
  other unfinished tasks.
* l_lib_gate-3: a takeover whose restored unfinished tasks are all held again says so (no 「下载继续」), in the notice
  and in the 15 s message.
"""
from __future__ import annotations

import time
from pathlib import Path

from cozone.core import scheduler as S
from cozone.core.errors import ErrorKind
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings, login_cookie_file
from cozone.core.task_state import AUTO_UPDATE_LOST_NOTE, AUTO_UPDATE_NOTE
from cozone.engines import accounts
from cozone.gui import login_dialog as ld
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui import mw_tasks as MT
import test_first_login_gate as G
from test_first_login_gate import (DY, DY_URL, PASTED, FakeLoginWindow, back_to_sticky, close, gate_record, pump,
                                   restart, setup, subs_only)

app, win = G.app, G.win                     # (the fixtures of test_first_login_gate)
ERR = "抖音接口返回了意外的数据（测试）"


def last_attempt_fails(w, st) -> None:
    """``st``'s last attempt (its automatic retries used up) ends with the same TRANSIENT error."""
    with w.sched._lock:
        st.status = S.RUNNING
        st.retries = max(st.retries, int(w.s.auto_retry))
    w.sched._finish(st, [ERR], False, kind=ErrorKind.TRANSIENT)


def update_runs(w, tasks) -> None:
    """The automatic extractor update may run (平台多次失败), offline: it ends once the GUI took the parked tasks (in
    the program it downloads first - the GUI's queued change event is always in time for the park)."""
    w.s.check_updates = True
    w.sched.last_update_time = lambda: 0.0
    # (v0.16: 抖音's own engine is never updated automatically - the park is still the mechanism under test)
    w.sched.updatable_kernels = S.UPDATABLE_KERNELS + ("own",)

    def apply():
        end = time.monotonic() + 5.0
        while time.monotonic() < end and any(t.status == S.QUEUED for t in tasks):
            time.sleep(0.01)
        return {}
    w.sched.apply_updates = apply


def save_login(w) -> None:
    assert ld.WebLoginBrowser._save(FakeLoginWindow(w, "douyin")) == "saved"


# ====================================================================== unattended-1
def test_tasks_the_update_parks_wait_for_the_notice(win):
    """t0 / t1 failed for good (anonymously) before the save; t2 ran then.  t2 fails the same way while the notice
    waits - the third failure: the scheduler parks all three for its extractor update.  They wait with the notice's
    note and count in it; nothing starts with the 小号 although 抖音 has free slots; 「照常更新」 lets them go."""
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (3, 0)
    t0, t1, t2 = sorted(w.sched.tasks.values(), key=lambda t: t.order)
    last_attempt_fails(w, t0)
    last_attempt_fails(w, t1)
    w.s.limits["douyin"] = 1
    assert pump(3, lambda: t2.id in w.started)
    w.s.limits["douyin"] = 0
    update_runs(w, (t0, t1, t2))
    save_login(w)
    assert "douyin" in w._gates() and t2.status == S.RUNNING
    before = list(w.started)
    last_attempt_fails(w, t2)
    assert pump(5, lambda: all(t.status == S.PAUSED for t in (t0, t1, t2))), [(t.status, t.message) for t in
                                                                               (t0, t1, t2)]
    assert all(t.message == MS.GATE_TASK_WAIT for t in (t0, t1, t2))
    assert {t0.id, t1.id, t2.id} <= set(w._gates()["douyin"]["tasks"])
    assert "排队中的 3 个任务已先暂停" in w.notices.sticky
    w.s.limits["douyin"] = 3
    pump(1.0)
    assert w.started == before, "nothing started with the 小号 before the choice"
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_GO))     # 「照常更新」
    assert pump(3, lambda: {t0.id, t1.id, t2.id} <= set(w.started[len(before):]))
    login = {"file": str(login_cookie_file("douyin"))}
    assert all(t.spec.cookies == login for t in (t0, t1, t2))


def test_tasks_the_update_parks_wait_with_their_paused_subscriptions(win):
    """The checklist's first test: two subscription tasks failed for good before the save, 「先暂停这些订阅」, then the
    pasted logged-in profile of step 3 fails the same way (the third failure): the two wait with their subscriptions;
    the pasted one goes on as before; 「恢复登录前暂停的订阅」 lets them go."""
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (3, 0)
    t0, t1, t2 = sorted(w.sched.tasks.values(), key=lambda t: t.order)
    last_attempt_fails(w, t0)
    last_attempt_fails(w, t1)
    save_login(w)
    assert t2.status == S.PAUSED and t2.message == MS.GATE_TASK_WAIT
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))  # 「先暂停这些订阅」
    assert all(s.paused and s.login_paused for s in w.subs.items)
    p = w.sched.add(TaskSpec(url=PASTED, platform="douyin", kind="profile", out_dir=w.s.out_dir,
                             cookies=w.s.cookie_spec("douyin"), options=TaskOptions(max_items=3)))
    w.s.limits["douyin"] = 3
    assert pump(3, lambda: p.id in w.started)
    update_runs(w, (t0, t1))
    before = len(w.started)
    last_attempt_fails(w, p)
    assert pump(5, lambda: t0.status == S.PAUSED and t1.status == S.PAUSED), [(t.status, t.message) for t in (t0, t1)]
    assert (t0.message, t1.message) == (MS.GATE_TASK_SUBS, MS.GATE_TASK_SUBS)
    assert pump(5, lambda: p.id in w.started[before:]), "the pasted one: re-queued after the update, as before"
    assert t0.id not in w.started[before:] and t1.id not in w.started[before:]
    assert w._restore_login_paused() == "已恢复 3 个登录前暂停的订阅，继续了 3 个任务"
    assert pump(3, lambda: {t0.id, t1.id} <= set(w.started[before:]))


def test_a_task_parked_at_the_exit_waits_with_its_paused_subscription_after_the_restart(win):
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (3, 0)
    t0, _t1, _t2 = sorted(w.sched.tasks.values(), key=lambda t: t.order)
    save_login(w)
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))
    with w.sched._lock:                         # (it had failed before the save; the exit came while it was parked)
        t0.status, t0.message = S.QUEUED, AUTO_UPDATE_NOTE
        t0.spec.cookies = None
    w._save_tasks(force=True)
    s2 = Settings.load()
    s2.out_dir, s2.restore_tasks, s2.check_updates, s2.sub_auto_hours = w.s.out_dir, True, False, 0
    s2.max_tasks, s2.limits = 6, dict(s2.limits, douyin=2)
    before = len(w.started)
    w2 = mw.MainWindow(s2, start_in_tray=True)              # (autostart: the restored queue runs)
    try:
        b0 = w2.sched.tasks[t0.id]
        pump(1.0)
        assert (b0.status, b0.message) == (S.PAUSED, MS.GATE_TASK_SUBS) and t0.id not in w.started[before:]
        assert AUTO_UPDATE_LOST_NOTE != MS.GATE_TASK_SUBS
    finally:
        close(w2)


def test_a_parked_task_that_ran_with_the_login_is_not_held(win):
    """One that started after the save (it carried the login): its re-queue is no new use of the 小号."""
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    save_login(w)
    st = w.sched.add(TaskSpec(url=DY_URL.format(DY[0]), platform="douyin", kind="profile", out_dir=w.s.out_dir,
                              cookies=w.s.cookie_spec("douyin"), options=TaskOptions()))
    with w.sched._lock:
        st.status, st.message, st.started = S.QUEUED, AUTO_UPDATE_NOTE, time.time() + 1
    assert w._gate_parked(st) is None
    st.spec.cookies = None
    assert w._gate_parked(st) == MS.GATE_TASK_WAIT, "anonymous: held"
    with w.sched._lock:                         # (the update ended at once: only the re-queue is seen, not started yet)
        st.message, st.auto_updated = "内核已是最新，重新排队", True
    assert w._gate_parked(st) == MS.GATE_TASK_WAIT
    st.auto_updated = False
    assert w._gate_parked(st) is None, "a user's own re-queue is not the update's"


# ====================================================================== unattended-2
def test_update_all_in_the_subscriptions_window_waits_for_the_choice(win):
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    w.subs.add("https://x.com/nasa")
    save_login(w)
    assert "douyin" in w._gates()
    dlg = w._open_subscriptions()
    try:
        dlg._update(list(w.subs.items), all_=True)
        assert [t.spec.platform for t in w.sched.tasks.values()] == ["x"], "only the X task"
        assert w._last_queue["gated"] == {"douyin": 3}
        assert dlg.status.text() == ("已加入 1 个更新任务，3 个抖音订阅等通知栏里的选择（刚保存了登录）"
                                     "（新下载的作品会标「新」）")
        assert set(w._gates()["douyin"]["held"]) == {s.key for s in w.subs.items if s.platform == "douyin"}
    finally:
        dlg.close()
    back_to_sticky(w)
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_GO))     # 「照常更新」
    login = {"file": str(login_cookie_file("douyin"))}
    dy = [t for t in w.sched.tasks.values() if t.spec.platform == "douyin"]
    assert len(dy) == 3 and all(t.spec.cookies == login for t in dy)


def test_update_all_then_pause_these_subscriptions_leaves_no_douyin_task(win):
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    save_login(w)
    added, _skipped = w._update_all_from_dialog(list(w.subs.items))
    assert added == 0 and not w.sched.tasks
    assert any(x.startswith("订阅更新：没有加入任务，3 个抖音订阅等通知栏里的选择") for x in w.notices.texts())
    back_to_sticky(w)
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))
    assert not w.sched.tasks


def test_pause_these_subscriptions_covers_what_was_queued_for_them_meanwhile(win):
    """A subscription's own 「更新」 while the notice waits (the user's call) queues its task; 「先暂停这些订阅」 then
    holds it with its subscription."""
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    save_login(w)
    one = w.subs.find(DY_URL.format(DY[0]))
    assert w.update_subscriptions([one]) == (1, 0)
    (t,) = list(w.sched.tasks.values())
    assert t.status == S.QUEUED
    back_to_sticky(w)
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))
    assert (t.status, t.message) == (S.PAUSED, MS.GATE_TASK_SUBS)
    assert "已暂停 3 个抖音订阅（排队的 1 个任务也保持暂停）" in w.notices.texts()[-1]
    dlg = w._open_subscriptions()                   # (ux_docs-8 b: the count of the button's tooltip is subscriptions)
    try:
        assert dlg.btn_restore_login.toolTip().endswith("连同它们当时暂停的排队任务（3 个订阅）")
    finally:
        dlg.close()


# ====================================================================== unattended-3
def test_a_gate_whose_login_is_gone_at_the_start_ends(win):
    w = win
    setup(w)
    save_login(w)
    gated = [t.id for t in w.sched.tasks.values() if t.status == S.PAUSED]
    assert len(gated) == 4 and gate_record() is not None
    login_cookie_file("douyin").unlink()                    # (the export deleted / 退出登录 in a rollback)
    w2 = restart(w)
    try:
        assert w2._gates() == {} and gate_record() is None
        back = [w2.sched.tasks[i] for i in gated]
        assert all(t.status == S.QUEUED and not t.spec.cookies for t in back), [(t.status, t.message) for t in back]
        assert ("登录：抖音的登录现在用不了：登录前暂停的 4 个任务照常继续（开始时登录还用不了的不带登录）"
                in w2.notices.texts())
        assert not any(x.startswith("登录：保存了抖音登录") for x in w2.notices.texts())
        w2.subs.add(DY_URL.format("MS4wLjABAAAAlater"))
        assert w2.update_subscriptions([w2.subs.find(DY_URL.format("MS4wLjABAAAAlater"))], auto=True) == (1, 0)
        assert w2._last_queue["gated"] == {}
    finally:
        close(w2)


# ====================================================================== unattended-4
def test_the_notices_estimate_scans_the_platform_folder_once(win, monkeypatch):
    """60 subscriptions, 40 author folders: one read-only scan of the platform folder (it was one per subscription:
    150 subscriptions x 600 folders took seconds on the GUI thread); the estimate is what it was."""
    from pathlib import Path

    w = win
    subs = [w.subs.add(DY_URL.format(f"MS4wLjABAAAAmany{i:02d}"))[0] for i in range(60)]
    for i in range(40):
        folder = Path(w.s.out_dir) / "douyin" / f"作者{i:02d}"
        folder.mkdir(parents=True)
        accounts.add_key(folder, accounts.account_key("douyin", f"MS4wLjABAAAAmany{i:02d}"), f"作者{i:02d}")
    calls = []
    real = accounts.scan_platform
    monkeypatch.setattr(accounts, "scan_platform", lambda *a, **k: calls.append(a) or real(*a, **k))
    assert w._gate_scans("douyin", subs) == 0
    assert len(calls) == 1, len(calls)
    assert MS._claimed_folder([], "douyin:x", accounts.folder_keys) is None
    hit = MS._claimed_folder([str(Path(w.s.out_dir) / "douyin" / "作者03")], "douyin:MS4wLjABAAAAmany03",
                             accounts.folder_keys)
    assert hit is not None and hit.endswith("作者03")


# ====================================================================== unattended-5
def test_an_unattended_start_names_the_tasks_the_gate_holds_again(win):
    w = win
    subs_only(w)
    save_login(w)
    for k in range(3):
        w.sched.add(TaskSpec(url=DY_URL.format(f"MS4wLjABAAAAq{k}"), platform="douyin", kind="profile",
                             out_dir=w.s.out_dir, options=TaskOptions()))
    w.sched.add(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=w.s.out_dir,
                         options=TaskOptions()))
    pump(0.3)
    w._save_tasks(force=True)
    s2 = Settings.load()
    s2.out_dir, s2.restore_tasks, s2.check_updates, s2.sub_auto_hours = w.s.out_dir, True, False, 0
    s2.max_tasks, s2.limits = 0, dict(s2.limits, douyin=0)
    w2 = mw.MainWindow(s2, start_in_tray=True)
    try:
        want = "已恢复 4 个未完成任务并继续下载，其中 3 个抖音任务等通知栏里的选择（刚保存了登录）"
        texts = w2.notices.texts() + [str((getattr(w2, "_pending_restore", None) or ("",))[0])]
        assert want in texts, texts
    finally:
        close(w2)


# ====================================================================== ux_docs-4
def test_pause_these_subscriptions_after_pausing_them_by_hand_names_no_missing_button(win):
    w = win
    for sec in DY[:2]:
        w.subs.add(DY_URL.format(sec))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (2, 0)
    save_login(w)
    w.subs.set_paused([s.key for s in w.subs.items], True)
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))
    text = w.notices.texts()[-1]
    assert text == ("登录：通知里数到的抖音订阅都已暂停或删除，没有改动；排队的 2 个任务保持暂停："
                    "右键「继续」后会带小号下载")
    assert "恢复登录前暂停的订阅" not in text
    assert all((t.status, t.message) == (S.PAUSED, MS.GATE_TASK_HAND) for t in w.sched.tasks.values())
    assert not any(s.login_paused for s in w.subs.items), "paused by hand: never login_paused"


# ====================================================================== ux_docs-6
def test_the_paused_tasks_come_before_the_estimate(win):
    w = win
    setup(w)
    save_login(w)
    text = w.notices.current
    assert text.index("排队中的 4 个任务已先暂停") < text.index("约 2 个订阅会各做一次完整扫描")


# ====================================================================== gate-note
def test_the_tasks_of_a_notice_without_subscriptions_name_its_only_button(win):
    w = win
    st = w.sched.add(TaskSpec(url=PASTED, platform="douyin", kind="profile", out_dir=w.s.out_dir,
                              options=TaskOptions()))
    pump(0.2)
    save_login(w)
    assert (st.status, st.message) == (S.PAUSED, MS.GATE_TASK_GO)
    assert w.notices.action_labels == [MS.ACTION_GATE_GO]
    w2 = restart(w)
    try:
        back = w2.sched.tasks[st.id]
        assert (back.status, back.message) == (S.PAUSED, MS.GATE_TASK_GO) and "douyin" in w2._gates()
        assert w2.notices.action_labels == [MS.ACTION_GATE_GO]
    finally:
        close(w2)


def test_a_notice_that_counts_subscriptions_names_both_buttons(win):
    w = win
    w.subs.add(DY_URL.format(DY[0]))
    st = w.sched.add(TaskSpec(url=PASTED, platform="douyin", kind="profile", out_dir=w.s.out_dir,
                              options=TaskOptions()))
    pump(0.2)
    save_login(w)
    assert st.message == MS.GATE_TASK_WAIT and w.notices.action_labels == [MS.ACTION_GATE_PAUSE, MS.ACTION_GATE_GO]


# ====================================================================== v0.13 regression check (r_gate-1 … r_gate-6)
def _failed_before_the_save(w):
    """3 抖音 subscriptions updated; t0 / t1 fail for good anonymously (their retries used up); an X task fails too."""
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (3, 0)
    t0, t1, t2 = sorted(w.sched.tasks.values(), key=lambda t: t.order)
    last_attempt_fails(w, t0)
    last_attempt_fails(w, t1)
    x = w.sched.add(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=w.s.out_dir,
                             options=TaskOptions()))
    pump(0.3)
    last_attempt_fails(w, x)
    assert (t0.status, t1.status, x.status) == (S.FAILED, S.FAILED, S.FAILED)
    return t0, t1, t2, x


def test_retry_failed_while_the_notice_waits_holds_what_ran_without_the_login(win):
    """(r_gate-1) The toolbar 「重试失败」 (meant for the X task, say) while the notice waits: X starts; the 抖音 tasks
    that failed anonymously before the save wait with the notice's note and count in it - none starts with the 小号;
    「照常更新」 lets them go with the login."""
    w = win
    t0, t1, t2, x = _failed_before_the_save(w)
    save_login(w)
    w.s.limits["douyin"] = 3
    before = len(w.started)
    w._retry_failed()
    assert pump(3, lambda: x.id in w.started[before:])
    pump(0.5)
    assert {t0.id, t1.id} & set(w.started[before:]) == set(), "nothing started with the 小号 before the choice"
    assert all((t.status, t.message) == (S.PAUSED, MS.GATE_TASK_WAIT) for t in (t0, t1))
    assert {t0.id, t1.id, t2.id} <= set(w._gates()["douyin"]["tasks"])
    assert "排队中的 3 个任务已先暂停" in w.notices.sticky
    assert "重试失败：2 个抖音任务等通知栏里的选择（刚保存了登录）" in w.notices.texts()
    back_to_sticky(w)
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_GO))     # 「照常更新」
    assert pump(3, lambda: {t0.id, t1.id, t2.id} <= set(w.started[before:]))
    login = {"file": str(login_cookie_file("douyin"))}
    assert all(t.spec.cookies == login for t in (t0, t1, t2))


def test_retry_failed_after_pause_these_subscriptions_keeps_them_with_their_subscriptions(win):
    """(r_gate-1) After 「先暂停这些订阅」: they wait with their paused subscriptions; 「恢复登录前暂停的订阅」 lets
    them go with the login."""
    w = win
    t0, t1, t2, x = _failed_before_the_save(w)
    save_login(w)
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))
    w.s.limits["douyin"] = 3
    before = len(w.started)
    w._retry_failed()
    assert pump(3, lambda: x.id in w.started[before:])
    pump(0.5)
    assert {t0.id, t1.id} & set(w.started[before:]) == set()
    assert all((t.status, t.message) == (S.PAUSED, MS.GATE_TASK_SUBS) for t in (t0, t1))
    assert any(s.startswith("重试失败：2 个抖音任务跟着暂停的订阅等着") for s in w.notices.texts())
    assert w._restore_login_paused() == "已恢复 3 个登录前暂停的订阅，继续了 3 个任务"
    assert pump(3, lambda: {t0.id, t1.id, t2.id} <= set(w.started[before:]))
    login = {"file": str(login_cookie_file("douyin"))}
    assert all(t.spec.cookies == login for t in (t0, t1))


def test_retry_failed_of_xiaohongshu_tasks_that_needed_a_login(win):
    """(r_gate-1) 小红书: the NEED_LOGIN anonymous runs (what the notice's estimate counts as full scans) wait too."""
    w = win
    for uid in G.XHS:
        w.subs.add(G.XHS_URL.format(uid))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (2, 0)
    a, b = sorted(w.sched.tasks.values(), key=lambda t: t.order)
    for st in (a, b):
        with w.sched._lock:
            st.status = S.RUNNING
        w.sched._finish(st, ["小红书: 需要登录才能查看该用户的笔记"], False, kind=ErrorKind.NEED_LOGIN)
    pump(0.3)
    assert (a.status, b.status) == (S.NEED_LOGIN, S.NEED_LOGIN)
    picked = Path(w.s.out_dir).parent / "xhs_cookies.txt"
    picked.write_text(G.XHS_COOKIES, "utf-8")
    d = ld.ManualLoginDialog("xiaohongshu", w)
    try:
        d.apply_cookie_file(str(picked))                     # (a picked cookies.txt: the gate runs first)
    finally:
        d.deleteLater()
    assert "xiaohongshu" in w._gates()
    w.s.limits["xiaohongshu"] = 2
    before = len(w.started)
    w._retry_failed()
    pump(1.0)
    assert {a.id, b.id} & set(w.started[before:]) == set()
    assert all((t.status, t.message) == (S.PAUSED, MS.GATE_TASK_WAIT) for t in (a, b))


def test_retry_failed_of_a_task_that_ran_with_the_login_is_not_held(win):
    """(r_gate-1, must not change) A 抖音 task that failed with the login is retried at once - no new use of it."""
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    save_login(w)
    st = w.sched.add(TaskSpec(url=PASTED, platform="douyin", kind="profile", out_dir=w.s.out_dir,
                              cookies=w.s.cookie_spec("douyin"), options=TaskOptions()))
    pump(0.2)
    with w.sched._lock:
        st.status = S.QUEUED                     # (it ran with the login: not one the gate holds)
    last_attempt_fails(w, st)
    assert st.status == S.FAILED and w._gate_retry_note(st) is None
    w.s.limits["douyin"] = 1
    before = len(w.started)
    w._retry_failed()
    assert pump(3, lambda: st.id in w.started[before:])


def _parked_while_the_update_runs(w):
    """t0 / t1 failed for good before the save; t2 ran then and fails after it: the update that parks all three
    blocks until ``go`` is set."""
    import threading

    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (3, 0)
    t0, t1, t2 = sorted(w.sched.tasks.values(), key=lambda t: t.order)
    last_attempt_fails(w, t0)
    last_attempt_fails(w, t1)
    w.s.limits["douyin"] = 1
    assert pump(3, lambda: t2.id in w.started)
    w.s.limits["douyin"] = 0
    w.s.check_updates = True
    w.sched.last_update_time = lambda: 0.0
    w.sched.updatable_kernels = S.UPDATABLE_KERNELS + ("own",)      # (v0.16: as in update_runs)
    go, entered = threading.Event(), threading.Event()

    def apply():
        entered.set()
        go.wait(20)
        return {}
    w.sched.apply_updates = apply
    save_login(w)
    last_attempt_fails(w, t2)
    assert entered.wait(5)
    assert pump(5, lambda: all(t.status == S.PAUSED for t in (t0, t1, t2)))
    return (t0, t1, t2), go


def test_a_parked_task_the_gate_holds_is_an_ordinary_task_again(win):
    """(r_gate-2) Held at the park, the update's end no longer re-queues it: 「照常更新」 while the update still runs
    starts it as an ordinary task - a failure with the old extractor is retried, not final."""
    w = win
    ts, go = _parked_while_the_update_runs(w)
    try:
        assert all((t.auto_updated, t.retries) == (False, 0) for t in ts), [(t.auto_updated, t.retries) for t in ts]
        w.s.limits["douyin"] = 3
        before = len(w.started)
        assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_GO))
        assert pump(3, lambda: {t.id for t in ts} <= set(w.started[before:]))
        for t in ts:
            w.sched._finish(t, [ERR], False, kind=ErrorKind.TRANSIENT)
        pump(0.3)
        assert all(t.status == S.QUEUED and "自动重试" in t.message for t in ts), [(t.status, t.message) for t in ts]
    finally:
        go.set()


def test_a_parked_task_the_gate_held_at_the_exit_comes_back_as_an_ordinary_one(win):
    """(r_gate-2) The exit while the update runs: the held tasks come back with their retries and no update done."""
    w = win
    ts, go = _parked_while_the_update_runs(w)
    try:
        w2 = restart(w)
        try:
            back = [w2.sched.tasks[t.id] for t in ts]
            assert all((b.status, b.auto_updated, b.retries) == (S.PAUSED, False, 0) for b in back)
        finally:
            close(w2)
    finally:
        go.set()


def _tasks_only_gate_let_go_by_hand(w):
    a = w.sched.add(TaskSpec(url=DY_URL.format(DY[0]), platform="douyin", kind="profile", out_dir=w.s.out_dir,
                             options=TaskOptions()))
    b = w.sched.add(TaskSpec(url=DY_URL.format(DY[1]), platform="douyin", kind="profile", out_dir=w.s.out_dir,
                             options=TaskOptions()))
    pump(0.2)
    save_login(w)
    assert (a.message, b.message) == (MS.GATE_TASK_GO, MS.GATE_TASK_GO) and gate_record() is not None
    assert w._resume_tasks([a, b]) == 2                     # (right-click 继续 instead of the notice's button)
    for t in (a, b):                                         # (they ran and ended meanwhile)
        with w.sched._lock:
            t.status = S.DONE
        w.sched.on_change(t)
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    pump(0.2)


def test_update_all_for_a_gate_with_nothing_left_to_choose_queues_them(win):
    """(r_gate-3) A tasks-only gate whose tasks were let go by hand, 3 subscriptions added later: 「全部更新」 queues
    them (with the login) instead of holding them for a notice that is gone; the gate and its record end."""
    w = win
    _tasks_only_gate_let_go_by_hand(w)
    before = set(w.sched.tasks)
    added, _skipped = w._update_all_from_dialog(list(w.subs.items))
    new = [w.sched.tasks[i] for i in set(w.sched.tasks) - before]
    login = {"file": str(login_cookie_file("douyin"))}
    assert added == 3 and len(new) == 3 and all(t.spec.cookies == login for t in new)
    assert w._last_queue["gated"] == {} and w._last_gated_text() == ""
    assert "douyin" not in w._gates() and gate_record() is None
    assert not any("等通知栏里的选择" in s for s in w.notices.texts())


def test_the_timer_for_a_gate_with_nothing_left_to_choose_queues_them(win):
    w = win
    _tasks_only_gate_let_go_by_hand(w)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (3, 0)
    assert w._last_queue["gated"] == {} and "douyin" not in w._gates()


def _subscription_task_running_at_the_save(w):
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (3, 0)
    t0, t1, t2 = sorted(w.sched.tasks.values(), key=lambda t: t.order)
    w.s.limits["douyin"] = 1
    assert pump(3, lambda: t0.id in w.started)
    w.s.limits["douyin"] = 0
    save_login(w)
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))
    return t0, t1, t2


def _autostart(w):
    w._save_tasks(force=True)
    s2 = Settings.load()
    s2.out_dir, s2.restore_tasks, s2.check_updates, s2.sub_auto_hours = w.s.out_dir, True, False, 0
    s2.max_tasks, s2.limits = 0, dict(s2.limits, douyin=0)
    return mw.MainWindow(s2, start_in_tray=True)


def test_an_unattended_start_names_the_tasks_held_with_their_paused_subscriptions(win):
    """(r_gate-4) A subscription task ran when 「先暂停这些订阅」 was chosen, the exit came while it still ran, an X
    task was queued: the autostart's line says 1 task goes on and 1 waits with its paused subscription."""
    w = win
    t0, _t1, _t2 = _subscription_task_running_at_the_save(w)
    w.sched.add(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=w.s.out_dir,
                         options=TaskOptions()))
    pump(0.2)
    w2 = _autostart(w)
    try:
        assert (w2.sched.tasks[t0.id].status, w2.sched.tasks[t0.id].message) == (S.PAUSED, MS.GATE_TASK_SUBS)
        want = "已恢复 2 个未完成任务并继续下载" + MT.RESTORE_SUBS_HELD.format(k=1, platforms="抖音")
        texts = w2.notices.texts() + [str((getattr(w2, "_pending_restore", None) or ("",))[0])]
        assert want in texts, texts
    finally:
        close(w2)


def test_an_unattended_start_whose_restored_tasks_all_wait_says_so(win):
    """(r_gate-4) ... and when that one was the only unfinished task: nothing goes on, and the line says so."""
    w = win
    t0, _t1, _t2 = _subscription_task_running_at_the_save(w)
    w2 = _autostart(w)
    try:
        want = MT.RESTORE_ALL_SUBS_HELD.format(n=1, platforms="抖音")
        texts = w2.notices.texts() + [str((getattr(w2, "_pending_restore", None) or ("",))[0])]
        assert want in texts and not any("继续下载" in s for s in texts if s.startswith("已恢复")), texts
    finally:
        close(w2)


def test_a_visible_start_whose_gate_ends_keeps_the_queue_paused(win):
    """(r_gate-5) A visible start whose only unfinished tasks are the gate's paused ones, the login export deleted:
    the gate ends and its tasks are queued again - they wait for 继续队列 like every restored task; the notice does
    not promise 「不带登录」 for those that start once a login is there again."""
    w = win
    for k in range(3):
        w.sched.add(TaskSpec(url=DY_URL.format(DY[k]), platform="douyin", kind="profile", out_dir=w.s.out_dir,
                             options=TaskOptions()))
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    pump(0.2)
    save_login(w)
    assert all(t.status == S.PAUSED for t in w.sched.tasks.values())
    login_cookie_file("douyin").unlink()
    w._save_tasks(force=True)
    s2 = Settings.load()
    s2.out_dir, s2.restore_tasks, s2.check_updates, s2.sub_auto_hours = w.s.out_dir, True, False, 0
    s2.max_tasks, s2.limits = 6, dict(s2.limits, douyin=2)
    before = len(w.started)
    w2 = mw.MainWindow(s2)                                  # (a visible start)
    try:
        pump(1.0)
        assert w2.sched.paused and w2._restore_hint == MT.RESTORE_HINT.format(n=3)
        assert len(w.started) == before and all(t.status == S.QUEUED for t in w2.sched.tasks.values())
        assert ("登录：" + MS.GATE_LOGIN_GONE.format(label="抖音", k=3)) in w2.notices.texts()
        w2._set_paused(False)                                # 继续队列
        assert pump(3, lambda: len(w.started) - before == 2)
        assert all(not w2.sched.tasks[i].spec.cookies for i in w.started[before:])
    finally:
        close(w2)


def test_a_notice_whose_counted_subscriptions_were_deleted_changes_its_form(win):
    """(r_gate-6) The subscriptions the notice counted are deleted while it waits; a running task of the platform is
    queued again (K + 1): the notice becomes the tasks-only one with its only button, and both tasks name it."""
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    p = w.sched.add(TaskSpec(url=PASTED, platform="douyin", kind="profile", out_dir=w.s.out_dir, options=TaskOptions()))
    run = w.sched.add(TaskSpec(url=DY_URL.format("MS4wLjABAAAArunning"), platform="douyin", kind="profile",
                               out_dir=w.s.out_dir, options=TaskOptions()))
    w.s.limits["douyin"] = 1
    assert pump(3, lambda: p.status == S.RUNNING or run.status == S.RUNNING)
    running, queued = (p, run) if p.status == S.RUNNING else (run, p)
    w.s.limits["douyin"] = 0
    save_login(w)
    assert w.notices.action_labels == [MS.ACTION_GATE_PAUSE, MS.ACTION_GATE_GO]
    w.subs.remove([s.key for s in w.subs.items])
    with w.sched._lock:
        w.sched._requeue(running, keep_logs=True)
    w.sched.on_change(running)
    assert pump(3, lambda: running.status == S.PAUSED)
    pump(0.3)
    assert w.notices.current == "登录：" + MS.GATE_ONLY_TASKS.format(label="抖音", k=2)
    assert w.notices.action_labels == [MS.ACTION_GATE_GO]
    assert (queued.message, running.message) == (MS.GATE_TASK_GO, MS.GATE_TASK_GO)


# ====================================================================== v0.13 light check (l_lib_gate-2 / -3)
def test_a_visible_start_whose_gate_ends_counts_its_tasks_next_to_other_unfinished_ones(win):
    """(l_lib_gate-2) r_gate-5 with an X task unfinished too: the sticky hint counts the gate's 3 tasks as well (it
    said 1) - 继续队列 starts all 4."""
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (3, 0)
    save_login(w)
    assert all(t.status == S.PAUSED for t in w.sched.tasks.values())
    w.sched.add(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=w.s.out_dir,
                         options=TaskOptions()))
    pump(0.2)
    login_cookie_file("douyin").unlink()
    w._save_tasks(force=True)
    s2 = Settings.load()
    s2.out_dir, s2.restore_tasks, s2.check_updates, s2.sub_auto_hours = w.s.out_dir, True, False, 0
    s2.max_tasks, s2.limits = 6, dict(s2.limits, douyin=3)
    before = len(w.started)
    w2 = mw.MainWindow(s2)                                  # (a visible start)
    try:
        pump(0.5)
        assert w2.sched.paused and w2._restore_hint == MT.RESTORE_HINT.format(n=4)
        assert w2.statusBar().currentMessage() == w2._restore_hint
        assert len(w.started) == before and all(t.status == S.QUEUED for t in w2.sched.tasks.values())
        w2._set_paused(False)                                # 继续队列
        assert pump(3, lambda: len(w.started) - before == 4)
    finally:
        close(w2)


def _takeover(w, og_tmp, check) -> None:
    """The start that takes over this one (an upgrade: ``resume_restored``; the old instance said its version)."""
    from PySide6.QtWidgets import QApplication

    from cozone.gui import app as gui_app

    w._save_tasks(force=True)
    s2 = Settings.load()
    s2.out_dir, s2.restore_tasks, s2.check_updates, s2.sub_auto_hours = w.s.out_dir, True, False, 0
    s2.max_tasks, s2.limits = 0, dict(s2.limits, douyin=0, xiaohongshu=0)
    guard = gui_app.SingleInstance("og-test-takeover-held", QApplication.instance(), version="0.13.0",
                                   location=str(og_tmp / "new"))
    guard.took_over = {"answered": True, "version": "0.12.0", "pid": 1, "location": str(og_tmp / "old")}
    try:
        w2 = mw.MainWindow(s2, resume_restored=True)
        try:
            assert not w2.sched.paused
            check(w2)
            assert not any("下载继续" in s for s in w2.notices.texts() if s.startswith("已接管")), w2.notices.texts()
        finally:
            close(w2)
    finally:
        guard.setParent(None)
        guard.deleteLater()


def _running_at_the_save(w):
    """3 抖音 subscriptions updated, the first task runs when the login is saved (the exit interrupts it)."""
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (3, 0)
    t0 = sorted(w.sched.tasks.values(), key=lambda t: t.order)[0]
    w.s.limits["douyin"] = 1
    assert pump(3, lambda: t0.id in w.started)
    w.s.limits["douyin"] = 0
    save_login(w)
    return t0


def _all_held(t0, note, tmpl):
    def check(w2):
        b = w2.sched.tasks[t0.id]
        assert (b.status, b.message) == (S.PAUSED, note)
        assert tmpl.format(ver="（v0.12.0）", n=1, platforms="抖音") in w2.notices.texts(), w2.notices.texts()
        assert w2.statusBar().currentMessage() == tmpl.format(ver=" ", n=1, platforms="抖音")
    return check


def test_a_takeover_whose_restored_tasks_all_wait_with_their_paused_subscriptions_says_so(win, og_tmp):
    """(l_lib_gate-3) A takeover whose only unfinished task waits with its subscription (「先暂停这些订阅」): the notice
    and the 15 s message say so instead of 「下载继续，其中 1 个…等着」."""
    w = win
    t0 = _running_at_the_save(w)
    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))
    assert MT.RESTORE_TAKEOVER_ALL_SUBS_HELD.format(ver=" ", n=1, platforms="抖音") == (
        "已接管另一个 COZONE 的 1 个未完成任务：都是抖音任务，"
        "跟着暂停的订阅等着（在「订阅」窗口点「恢复登录前暂停的订阅」继续）")
    _takeover(w, og_tmp, _all_held(t0, MS.GATE_TASK_SUBS, MT.RESTORE_TAKEOVER_ALL_SUBS_HELD))


def test_a_takeover_whose_restored_tasks_all_wait_for_the_notice_says_so(win, og_tmp):
    """(l_lib_gate-3) ... and when it waits for the notice's choice (nothing chosen before the exit)."""
    w = win
    t0 = _running_at_the_save(w)
    assert MT.RESTORE_TAKEOVER_ALL_GATED.format(ver="（v0.12.0）", n=1, platforms="抖音") == (
        "已接管另一个 COZONE（v0.12.0）的 1 个未完成任务：都是抖音任务，等通知栏里的选择（刚保存了登录）")
    _takeover(w, og_tmp, _all_held(t0, MS.GATE_TASK_WAIT, MT.RESTORE_TAKEOVER_ALL_GATED))


def test_a_takeover_whose_restored_tasks_wait_for_both_says_so(win, og_tmp):
    """(l_lib_gate-3) A 抖音 task waits for the notice and a 小红书 one with its paused subscription: 「…，都没有继续
    下载」 and both named (as the unattended start's RESTORE_ALL_HELD)."""
    w = win
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    for uid in G.XHS:
        w.subs.add(G.XHS_URL.format(uid))
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (5, 0)
    first = {}
    for p in ("douyin", "xiaohongshu"):
        first[p] = sorted((t for t in w.sched.tasks.values() if t.spec.platform == p), key=lambda t: t.order)[0]
        w.s.limits[p] = 1
        assert pump(3, lambda p=p: first[p].id in w.started)
        w.s.limits[p] = 0
    save_login(w)                                            # 抖音: the notice waits
    picked = Path(w.s.out_dir).parent / "xhs_cookies.txt"
    picked.write_text(G.XHS_COOKIES, "utf-8")
    d = ld.ManualLoginDialog("xiaohongshu", w)
    try:
        d.apply_cookie_file(str(picked))
    finally:
        d.deleteLater()
    back_to_sticky(w)
    assert w._gate_pause_subs("xiaohongshu") == 2            # 小红书: 「先暂停这些订阅」

    def check(w2):
        assert [(w2.sched.tasks[first[p].id].status, w2.sched.tasks[first[p].id].message)
                for p in ("douyin", "xiaohongshu")] == [(S.PAUSED, MS.GATE_TASK_WAIT), (S.PAUSED, MS.GATE_TASK_SUBS)]
        gate = (MT.RESTORE_GATED.format(k=1, platforms="抖音") + MT.RESTORE_SUBS_HELD.format(k=1, platforms="小红书"))
        assert MT.RESTORE_TAKEOVER_ALL_HELD.format(ver="（v0.12.0）", n=2) + gate in w2.notices.texts()
        assert w2.statusBar().currentMessage() == MT.RESTORE_TAKEOVER_ALL_HELD.format(ver=" ", n=2) + gate
    _takeover(w, og_tmp, check)

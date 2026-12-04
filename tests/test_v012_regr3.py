"""v0.12 final review, third regression round: the disk waits, the notice that follows them, the folder claims after
修改链接 and the whole-list request of a B站 list (one test per fix; ids in the docstrings).

The scheduler runs without its loop thread (``_tick`` / ``_finish`` / ``go_on_disk`` are driven by hand, ``_run`` only
records), every drive answers from a dict (``drives``); no worker, no network.  The folder tests use the repo's own
claim code (``engines.accounts``) and an offscreen MainWindow (修改链接, 「文件夹改名…」's owners).
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from cozone.core import scheduler as S
from cozone.core import task_state as TS
from cozone.core.errors import ErrorKind, RateLimitedError
from cozone.core.models import TaskOptions, TaskSpec

GB = TS.GB
MB = 1024 * 1024
T0 = 1_800_000_000.0
TOTAL = 1000 * GB


def _close_window(w) -> None:
    from tests import qt_helpers

    w._shutdown()
    w.hide()
    w.deleteLater()
    qt_helpers.flush_deferred_deletes()


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _wait(pred, timeout: float = 5.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


@pytest.fixture
def drives(monkeypatch):
    """Free bytes per drive letter (``drives["d"] = 2.5 * GB``); every drive is there."""
    free: dict = {"d": 50 * GB, "e": 50 * GB}
    monkeypatch.setattr(S, "free_space", lambda path: (int(free[str(path)[:1].lower()]), TOTAL)
                        if str(path)[:1].lower() in free else None)
    monkeypatch.setattr(S, "root_available", lambda path: True)
    return free


@pytest.fixture
def sch(monkeypatch, fresh_appdata, drives):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    sched = S.Scheduler(lambda: (8, {"bilibili": 8, "weibo": 8, "douyin": 1}), lambda st: None, auto_retry=lambda: 2)
    sched.clock = Clock(T0)
    sched.locals, sched.texts, sched.overs = [], [], []
    sched.on_local = lambda what, text: sched.locals.append((what, text))
    sched.on_local_text = lambda what, text: sched.texts.append((what, text))
    sched.on_local_over = lambda what, how: sched.overs.append((what, how))
    sched.check_updates = lambda: False
    sched._probes.ttl = 0.0
    sched.started = started
    sched.reserve = {"gb": 2.0}
    sched.get_reserve_gb = lambda: sched.reserve["gb"]
    sched.out = {"dir": "D:\\og"}

    def refresh(spec):                                  # (gui/main_window._refresh_spec)
        spec.out_dir = sched.out["dir"]
        spec.options.min_free_mb = int(sched.reserve["gb"] * 1024)
    sched.refresh_spec = refresh
    yield sched
    sched.shutdown()


def _add(sched, i: int, platform: str = "bilibili") -> S.TaskState:
    url = {"bilibili": f"https://space.bilibili.com/{1000 + i}", "weibo": f"https://weibo.com/u/{1000 + i}",
           "douyin": f"https://www.douyin.com/user/MS4wLjABAAAA{1000 + i}"}[platform]
    return sched.add(TaskSpec(url=url, platform=platform, kind="profile", out_dir=sched.out["dir"],
                              options=TaskOptions(min_free_mb=int(sched.reserve["gb"] * 1024))))


def _running(sched, i: int, platform: str = "bilibili", ok: int = 0) -> S.TaskState:
    st = _add(sched, i, platform)
    st.status, st.ok = S.RUNNING, ok
    return st


def _refused(free_gb: float, need_gb: float, reserve_gb: float = 2.0) -> str:
    """engines/base.MediaDownloader._check_room's text."""
    need = int(need_gb * GB)
    size = TS.gb_text(need) if need >= 1024 * MB else f"{max(1, round(need / MB))} MB"
    return (f"磁盘空间不足：剩余 {TS.gb_text(free_gb * GB)}，这个文件需要 {size}，下载后会"
            f"{TS.RESERVE_TAG} {TS.gb_text(reserve_gb * GB)}")


def _fail(sched, st, err: str) -> None:
    st.status = S.RUNNING
    sched._finish(st, [err], False, kind=ErrorKind.LOCAL, local="disk")


def _tick(sched, n: int = 1) -> None:
    for _ in range(n):
        sched._tick()
    time.sleep(0.05)


DISK_MSG = "OSError: [Errno 28] No space left on device"


# ====================================================================== the band wait (diskmodel-1, scheduler-1 / -4)
def test_a_band_wait_names_the_room_its_own_file_needs(sch, drives):
    """(diskmodel-1) A 2.6 GB file refused at 2.5 GB free (保留空间 2 GB) waited for 保留空间 + 1 GB: at 3.1 GB it
    restarted (a whole listing), was refused again and turned into an hourly wait.  It waits for room for that file."""
    drives["d"] = 2.5 * GB
    x = _running(sch, 0)
    _fail(sch, x, _refused(2.5, 2.6))
    need = int(4.7 * GB)                            # (2 GB + 2.65 GB, up to 0.1 GB)
    assert x.local_wait == "disk" and f"空出到 {TS.gb_text(need)} 以上后继续" in x.message, x.message
    assert sch.locals == [("disk", S.DISK_BAND_NOTICE.format(free="2.5 GB", reserve="2 GB", need=TS.gb_text(need)))]
    drives["d"] = 3.1 * GB
    _tick(sch, 2)
    assert sch.started == [] and x.local_wait == "disk"
    drives["d"] = need + 1
    _tick(sch)
    assert _wait(lambda: sch.started == [x.id]) and sch.overs == [("disk", "back")]


def test_each_task_of_a_band_wait_goes_on_when_its_own_file_fits(sch, drives):
    """(diskmodel-1) One wait holds a 0.5 GB and a 2.6 GB file: the small one goes on at 保留空间 + 1 GB, the big one
    keeps waiting; the notice names the room for both (told again in place when the bigger file joined)."""
    drives["d"] = 2.5 * GB
    y, x = _running(sch, 0), _running(sch, 1)
    _fail(sch, y, _refused(2.5, 0.5))
    assert sch.locals == [("disk", S.DISK_BAND_NOTICE.format(free="2.5 GB", reserve="2 GB", need="3 GB"))]
    _fail(sch, x, _refused(2.5, 2.6))
    need = int(4.7 * GB)                            # (2 GB + 2.65 GB, up to 0.1 GB)
    assert len(sch.locals) == 1, "no second balloon"
    assert sch.texts == [("disk", S.DISK_BAND_NOTICE.format(free="2.5 GB", reserve="2 GB", need=TS.gb_text(need)))]
    drives["d"] = 3.1 * GB
    _tick(sch)
    assert _wait(lambda: sch.started == [y.id]) and x.local_wait == "disk" and sch.overs == []
    assert "下一个文件放不下" in x.message and TS.gb_text(need) in x.message
    drives["d"] = need + 1
    _tick(sch)
    assert _wait(lambda: sch.started == [y.id, x.id]) and sch.overs == [("disk", "back")]


def test_tasks_a_band_wait_held_wait_again_without_listing_their_profiles(sch, drives):
    """(scheduler-1) Room for one file came, every task of the band wait was let go; 抖音 runs one at a time, so the
    others were still queued when the first was refused again: each of them started, listed its profile and was refused
    once more.  They wait with it at once now - also after a restart (the flag is saved with a queued task)."""
    drives["d"] = 2.4 * GB
    tasks = [_running(sch, i, "douyin") for i in range(3)]
    for st in tasks:
        _fail(sch, st, _refused(2.4, 0.5))
    drives["d"] = 3.1 * GB
    _tick(sch)
    assert _wait(lambda: len(sch.started) == 1)
    first = sch.tasks[sch.started[0]]
    drives["d"] = 2.4 * GB                                    # (the first file took the room again)
    _fail(sch, first, _refused(2.4, 0.5))
    _tick(sch, 2)
    assert sch.started == [first.id], "the others wait with it, no listing each"
    assert all(t.local_wait == "disk" for t in tasks)
    others = [t for t in tasks if t is not first]
    back = TS.TaskState.from_dict(others[0].to_dict())
    assert back.status == S.QUEUED and back.band_need == others[0].band_need > 0


def test_a_lowered_reserve_lets_a_band_wait_go_on_once_its_file_fits(sch, drives):
    """(scheduler-4 / ui-4) 2.4 GB free, a 0.6 GB file refused (保留空间 2 GB): 保留空间 lowered to 1.5 GB, the file
    fits now - the task waited for 2.5 GB all the same."""
    drives["d"] = 2.4 * GB
    x = _running(sch, 0)
    _fail(sch, x, _refused(2.4, 0.6))
    _tick(sch)
    assert sch.started == []
    sch.reserve["gb"] = 1.5
    _tick(sch)
    assert _wait(lambda: sch.started == [x.id])


# ====================================================================== the notice follows the wait (S3)
def test_an_hourly_wait_that_turns_into_a_band_wait_is_told_anew(sch, drives):
    """(scheduler-2 / ui-3 c) A file too big for 保留空间 at 4 GB free: 「…每小时也会再试一次」.  Its hourly retry is
    refused at 2.5 GB, now a wait for room, never retried hourly: told (the bar promised an hourly retry)."""
    drives["d"] = 4 * GB
    x = _running(sch, 0)
    _fail(sch, x, _refused(4, 3))
    assert sch.locals == [("disk", S.DISK_BIG_NOTICE.format(free="4 GB", reserve="2 GB"))]
    sch.clock.t += S.DISK_RETRY + 1
    _tick(sch)
    assert _wait(lambda: sch.started == [x.id])
    drives["d"] = 2.5 * GB
    _fail(sch, x, _refused(2.5, 0.4))
    assert sch.locals[1:] == [("disk", S.DISK_BAND_NOTICE.format(free="2.5 GB", reserve="2 GB", need="3 GB"))]


def test_a_band_wait_that_turns_into_the_drive_wide_wait_says_so_in_place(sch, drives):
    """(scheduler-3 / ui-3 a) A band wait, then the drive drops below 保留空间: every task of the drive waits.  The
    notice kept 「…下一个文件放不下…」; it says the drive-wide wait now - without a second balloon (the same room to
    make)."""
    drives["d"] = 2.4 * GB
    x = _running(sch, 0)
    _fail(sch, x, _refused(2.4, 0.5))
    drives["d"] = 1.5 * GB
    y = _add(sch, 1)
    _tick(sch)
    assert y.local_wait == "disk" and x.local_wait == "disk" and len(sch.locals) == 1
    assert sch.texts == [("disk", S.DISK_LOW_NOTICE.format(free="1.5 GB", reserve="2 GB", need="3 GB"))]
    _tick(sch)
    assert len(sch.texts) == 1, "once"


def test_a_raised_reserve_changes_the_room_the_notice_names(sch, drives):
    """(ui-3 b) 保留空间 raised from 2 to 3 GB while the drive waits: the wait ends at 4 GB, the notice said 3 GB."""
    drives["d"] = 1.5 * GB
    _add(sch, 0)
    _tick(sch)
    assert sch.locals == [("disk", S.DISK_LOW_NOTICE.format(free="1.5 GB", reserve="2 GB", need="3 GB"))]
    sch.reserve["gb"] = 3.0
    _tick(sch)
    assert sch.texts == [("disk", S.DISK_LOW_NOTICE.format(free="1.5 GB", reserve="3 GB", need="4 GB"))]


def test_a_reserve_wait_kept_by_a_running_task_turning_blind_is_told_in_place(sch, drives):
    """(diskmodel-9) A 保留空间 wait nobody queued keeps (a task of the drive runs), the space comes back, then that
    task's write fails although the drive reports plenty: an hourly wait - the bar promised 「剩余 3 GB 以上」."""
    drives["d"] = 1.6 * GB
    q, r = _add(sch, 0), _running(sch, 1)
    _tick(sch)
    assert q.local_wait == "disk" and len(sch.locals) == 1
    assert sch.pause(q.id)
    drives["d"] = 201.6 * GB
    _fail(sch, r, DISK_MSG)
    assert sch.texts == [("disk", S.DISK_BLIND_NOTICE)] and len(sch.locals) == 1


def test_writes_failing_on_a_misreporting_drive_never_pop_a_third_balloon(sch, drives):
    """(diskmodel-10) A file too big for 保留空间, a write that fails although the drive reports plenty, the hourly
    retry, the same again: every 「写不进去」 used to pop a balloon (three within one shortage)."""
    sch.reserve["gb"] = 1.5
    drives["d"] = 2.5 * GB
    a, b, c = _running(sch, 0), _running(sch, 1), _running(sch, 2)
    _fail(sch, a, _refused(2.5, 1.2, 1.5))
    _fail(sch, b, DISK_MSG)
    sch.clock.t += S.DISK_RETRY + 1
    _tick(sch)
    _fail(sch, a, _refused(2.5, 1.2, 1.5))
    _fail(sch, c, DISK_MSG)
    assert len(sch.locals) <= 2 and sch.texts, (sch.locals, sch.texts)


def test_shown_free_space_is_never_rounded_up_to_the_limit_it_is_below(sch):
    """(ui-7) 「剩余 3 GB，…空出到 3 GB 以上后继续」 at 2.96 GB free; 「只剩 2 GB，低于…保留空间 2 GB」 at 1.97 GB."""
    t = S.disk_wait_text(int(2.96 * GB), 2 * GB, 0.0, True, 3 * GB)
    assert t == "等待磁盘空间：剩余 2.9 GB，下一个文件放不下，空出到 3 GB 以上后继续（保留 2 GB）"
    assert S.disk_wait_text(int(1.97 * GB), 2 * GB) == "等待磁盘空间：剩余 1.9 GB（保留 2 GB）"
    assert S.disk_wait_text(int(2.3 * GB), 2 * GB, 0.0, True, 3 * GB).startswith("等待磁盘空间：剩余 2.3 GB，")


# ====================================================================== 「仍然继续」 (diskmodel-2 / -3 / -6)
def test_go_on_is_not_undone_by_a_worker_that_started_before_the_click(sch, drives):
    """(diskmodel-3 / scheduler-5) Below 保留空间 the drive waits; 「仍然继续」; a worker that started before the click
    still checks 保留空间 and is refused: that closed the drive again with a new balloon.  It starts again without the
    check."""
    drives["d"] = int(1.95 * GB)
    t2 = _running(sch, 1)                                       # (its worker checks 保留空间 2 GB)
    t1 = _running(sch, 0)
    _fail(sch, t1, _refused(1.95, 0.5))
    assert t1.local_wait == "disk" and len(sch.locals) == 1
    rk = TS.root_key("D:\\og")
    assert sch.go_on_disk() == 1 and rk in sch._disk_go
    _fail(sch, t2, _refused(1.95, 1.1))
    assert rk in sch._disk_go and rk not in sch._disk_holds and len(sch.locals) == 1 and t2.disk_strikes == 0
    assert (t2.status, t2.local_wait, t2.message) == (S.QUEUED, "", S.GO_ON_RESTART)
    _tick(sch)
    assert _wait(lambda: sorted(sch.started) == sorted([t1.id, t2.id]))


def test_go_on_while_the_refused_task_runs_its_hourly_retry_covers_it(sch, drives):
    """(diskmodel-2) The notice stays while the refused task runs its hourly retry; 「仍然继续」 then covered nothing,
    its next refusal parked silently and it ended FAILED.  It starts again without the check."""
    drives["d"] = 3.2 * GB
    x = _running(sch, 0)
    _fail(sch, x, _refused(3.2, 1.8))
    sch.clock.t += S.DISK_RETRY + 1
    _tick(sch)
    assert _wait(lambda: sch.started == [x.id]) and x.status == S.RUNNING
    rk = TS.root_key("D:\\og")
    assert sch.go_on_disk() == 0 and rk in sch._disk_go and sch._disk_go_free[rk] == int(3.2 * GB)
    _fail(sch, x, _refused(3.2, 1.8))
    assert (x.status, x.local_wait) == (S.QUEUED, "") and rk in sch._disk_go and x.message == S.GO_ON_RESTART
    _tick(sch)
    assert _wait(lambda: sch.started == [x.id, x.id])


def test_go_on_never_lets_a_task_start_on_a_new_download_folder_below_the_reserve(sch, drives):
    """(diskmodel-6) 暂停队列, 下载目录 changed to a drive below 保留空间 while the task ran on the old one; its refusal
    parks it there, 「仍然继续」 releases it before any pass refreshed it: the gates judged the old drive, the start
    moved it to the new one below 保留空间.  The new drive's gate judges it first now."""
    drives["d"], drives["e"] = 3.5 * GB, 1.5 * GB
    x = _running(sch, 0)
    sch.set_paused(True)
    sch.out["dir"] = "E:\\og"
    _fail(sch, x, _refused(3.5, 1.6))
    assert sch.go_on_disk() == 1
    sch.set_paused(False)
    _tick(sch, 2)
    assert sch.started == [] and x.local_wait == "disk" and x.spec.out_dir == "E:\\og"
    assert sch.locals[-1] == ("disk", S.DISK_LOW_NOTICE.format(free="1.5 GB", reserve="2 GB", need="3 GB"))


# ====================================================================== stale checks, flags, ends
def test_a_refusal_with_the_reserve_a_task_started_with_restarts_after_it_was_lowered(sch, drives):
    """(diskmodel-7) 保留空间 turned off while a task ran: its worker's refusal (2 GB) became an hourly
    「下一个文件放不下（保留 0 MB）」 wait.  The setting now decides: it starts again at once."""
    drives["d"] = 2.1 * GB
    x = _running(sch, 0)
    sch.reserve["gb"] = 0.0
    _fail(sch, x, _refused(2.1, 1.1))
    assert (x.status, x.local_wait) == (S.QUEUED, "") and sch._disk_holds == {}
    assert sch.locals == [] and x.disk_strikes == 0 and x.message == S.RESERVE_RESTART
    _tick(sch)
    assert _wait(lambda: sch.started == [x.id]) and x.spec.options.min_free_mb == 0


def test_a_done_below_the_reserve_never_says_the_space_is_back(sch, drives):
    """(diskmodel-8) The hourly retry of a refused file writes files, other programs filled the drive meanwhile: its
    DONE said 「磁盘空间够了」 at 1.9 GB free (保留空间 2 GB), and the next pass told a new shortage."""
    drives["d"] = 3.2 * GB
    x = _running(sch, 0)
    _fail(sch, x, _refused(3.2, 1.8))
    sch.clock.t += S.DISK_RETRY + 1
    _tick(sch)
    assert _wait(lambda: sch.started == [x.id])
    drives["d"] = 1.9 * GB
    x.ok = 1
    sch._finish(x, [], False)
    assert x.status == S.DONE and sch.overs == []


def test_a_download_folder_change_between_two_short_drives_keeps_the_new_notice(sch, drives, monkeypatch):
    """(diskmodel-4) A task waits for space on D; 下载目录 -> E, short as well: E's notice was told first and D's
    'idle' end, delivered after it, took it off the bar."""
    drives["d"], drives["e"] = 0.5 * GB, 0.5 * GB
    x = _add(sch, 0, "weibo")
    _tick(sch)
    assert x.local_wait == "disk" and len(sch.locals) == 1
    sch.out["dir"] = "E:\\og"
    _tick(sch)
    assert x.spec.out_dir == "E:\\og" and x.local_wait == "disk" and len(sch.locals) == 2
    assert sch.overs == [], "no end of the shortage between the two notices"


def test_resume_starts_a_new_episode_and_keeps_no_old_wait(sch, drives):
    """(diskmodel-5) 继续 kept the flags of a wait dropped while the task was paused: while it ran, a later shortage
    whose task was paused kept its notice (nothing waited), and 「磁盘空间够了」 followed its DONE."""
    sch.reserve["gb"] = 3.0
    drives["d"] = 3.5 * GB
    t2 = _running(sch, 1)
    _fail(sch, t2, _refused(3.5, 2.5, 3.0))
    assert sch.pause(t2.id)
    _tick(sch)
    assert sch.overs == [("disk", "idle")]
    assert sch.resume(t2.id)
    _tick(sch)
    assert _wait(lambda: sch.started == [t2.id]) and not t2.disk_waited and not t2.disk_hit
    t1 = _running(sch, 0)
    _fail(sch, t1, _refused(3.5, 0.7, 3.0))
    assert len(sch.locals) == 2
    assert sch.pause(t1.id)
    _tick(sch)
    assert sch.overs == [("disk", "idle"), ("disk", "idle")]


def test_a_task_that_moved_to_another_download_folder_keeps_no_wait_of_its_old_drive(sch, drives):
    """(regr3 model) A task refused on D moved to the new 下载目录 E and runs there; a band wait on E whose task is then
    paused stayed told (the moved task counted as one that had waited for E's space)."""
    drives["d"], drives["e"] = 2.1 * GB, 2.5 * GB
    t3 = _running(sch, 2)
    sch.out["dir"] = "E:\\og"
    _fail(sch, t3, _refused(2.1, 0.4))
    _tick(sch)
    assert _wait(lambda: sch.started == [t3.id]) and t3.spec.out_dir == "E:\\og"
    t1 = _running(sch, 0)
    _fail(sch, t1, _refused(2.5, 1.5))
    assert sch.pause(t1.id)
    _tick(sch)
    assert sch.overs[-1] == ("disk", "idle") and not sch._announced


# ====================================================================== GUI: the notice takes the new text
def test_the_notice_bar_takes_a_told_problems_new_text_in_place(request, fresh_appdata):
    """(scheduler-3 / ui-3) ``NoticeBar.retext``: the persistent notice (also behind a short one) and its history entry
    take the new text - its count, buttons and place stay; a dismissed notice stays dismissed."""
    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.gui.notice_bar import NoticeBar

    bar = NoticeBar()

    def dispose_bar():
        bar.hide()
        bar.deleteLater()
        qt_helpers.flush_deferred_deletes()

    request.addfinalizer(dispose_bar)
    hit: list = []
    bar.push("剩余 2.4 GB，下一个文件放不下", title="磁盘空间不足", level="warn", key="local:disk",
             actions=[("仍然继续", lambda: hit.append(1))])
    bar.push("磁盘空间不足：另一次", title="磁盘空间不足", level="warn", key="local:disk",
             actions=[("仍然继续", lambda: hit.append(1))])
    assert bar.count_of("local:disk") == 2
    bar.push("已加入 3 个任务", timeout_ms=5000)
    assert bar.retext("local:disk", "只剩 1.5 GB，新的下载暂不开始", title="磁盘空间不足")
    assert bar.current == "已加入 3 个任务" and bar.sticky == "磁盘空间不足：只剩 1.5 GB，新的下载暂不开始"
    assert bar.count_of("local:disk") == 2
    assert bar.history_lines()[1].endswith("磁盘空间不足：只剩 1.5 GB，新的下载暂不开始 ×2"), bar.history_lines()
    bar._expire()
    assert bar.current == "磁盘空间不足：只剩 1.5 GB，新的下载暂不开始" and bar.action_labels == ["仍然继续"]
    bar.clear()
    assert bar.retext("local:disk", "写不进去", title="磁盘空间不足") and bar.current == "" and bar.sticky == ""
    assert not bar.retext("local:net", "x")


def test_the_window_follows_the_schedulers_new_text_without_a_balloon(request, fresh_appdata, og_tmp, monkeypatch):
    """(scheduler-3 / ui-3) ``Scheduler.on_local_text`` reaches the window (``Bridge.local_text``): the disk notice says
    the new text with its buttons, no balloon, no new episode."""
    from PySide6.QtWidgets import QApplication

    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw
    from cozone.gui import mw_tasks as MT
    from cozone.gui.main_window import MainWindow

    qt_helpers.silence_message_boxes(mw)
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = s.check_updates = s.health_probe = False
    w = MainWindow(s)
    try:
        w._set_paused(True)
        balloons: list = []
        monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: balloons.append(text))
        band = S.DISK_BAND_NOTICE.format(free="2.4 GB", reserve="2 GB", need="3 GB")
        low = S.DISK_LOW_NOTICE.format(free="1.5 GB", reserve="2 GB", need="3 GB")
        w.sched.on_local("disk", band)
        QApplication.processEvents()
        assert w.notices.current == f"磁盘空间不足：{band}" and len(balloons) == 1
        w.sched.on_local_text("disk", low)
        QApplication.processEvents()
        assert w.notices.current == f"磁盘空间不足：{low}" and len(balloons) == 1
        assert w.notices.action_labels == [MT.ACTION_OPEN_DIR, MT.ACTION_CLEANUP, MT.ACTION_GO_ON]
        assert w.notices.count_of("local:disk") == 1
    finally:
        _close_window(w)


# ====================================================================== folders after 修改链接
def _jpg(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff\xe0jpg")
    return str(path)


@pytest.fixture
def win(request, fresh_appdata, og_tmp, monkeypatch):
    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw
    from cozone.gui.main_window import MainWindow

    qt_helpers.silence_message_boxes(mw)
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = s.check_updates = s.health_probe = False
    w = MainWindow(s)
    w._set_paused(True)
    w.asked = []
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: w.asked.append(text) or True)
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: None)
    yield w
    _close_window(w)


def _sub_with_posts(w, url: str, folder: Path, name: str = "", auto: bool = True):
    sub, _ = w.subs.add(url)
    if name:
        sub.name, sub.name_auto = name, auto
    ids = [w.library.add_file(_jpg(folder / f"2026010{i + 1}_BV1xx411c7a{i}_1.jpg"), root=w.s.out_dir, new=True,
                              src=sub.key) for i in range(3)]
    assert all(i is not None for i in ids)
    return sub


def test_a_second_relink_never_records_the_second_account_in_the_first_ones_id_folder(win):
    """(folders-1) A's folder is named after its mid (its nickname could not be read).  修改链接 A -> B moved A's 「新」
    posts to B's key; 修改链接 B -> A (undo) then recorded B's id in A's folder: A downloaded everything again into a
    nickname folder, or B's works went into A's folder."""
    from cozone.engines import accounts

    out = Path(win.s.out_dir)
    folder = out / "bilibili" / "61610001"
    sub = _sub_with_posts(win, "https://space.bilibili.com/61610001", folder)
    win._relink_subscription(sub, "https://space.bilibili.com/72720002")
    win._relink_subscription(sub, "https://space.bilibili.com/61610001")
    assert sub.ident == "61610001" and accounts.folder_keys(folder) == frozenset()
    spec = TaskSpec(url="https://space.bilibili.com/72720002", platform="bilibili", kind="profile", out_dir=str(out))
    assert accounts.author_folder(spec, "乙号UP", "72720002") == out / "bilibili" / "乙号UP"


def test_a_folder_named_after_an_account_id_is_never_handed_to_another_account(win, og_tmp):
    """(folders-2 / ui-1) A B站 合集 whose UP主 card was refused saves under bilibili/<mid> and is auto-named
    「<mid> / 合集_…」; after 修改链接 to another UP主's 合集 that name led the other UP主's claim to <mid> (step 3),
    and 「文件夹改名…」 of <mid> recorded the other UP主 (its 「新」 posts moved there)."""
    from cozone.engines import accounts

    out = Path(win.s.out_dir)
    hint = "61610001 / 合集_合集甲"
    (out / "bilibili" / "61610001" / "合集_合集甲").mkdir(parents=True)
    spec = TaskSpec(url="https://space.bilibili.com/72720002/lists/222?type=season", platform="bilibili",
                    kind="collection", out_dir=str(out), folder_hint=hint)
    got = accounts.author_folder(spec, "乙号UP", "72720002")
    assert got == out / "bilibili" / "乙号UP" and accounts.folder_keys(out / "bilibili" / "61610001") == frozenset()
    own = TaskSpec(url="https://space.bilibili.com/61610001/lists/111?type=season", platform="bilibili",
                   kind="collection", out_dir=str(out), folder_hint=hint)
    assert accounts.author_folder(own, "61610001", "61610001") == out / "bilibili" / "61610001", "its own id: taken"
    # 「文件夹改名…」 after 修改链接: the subscription of the moved 「新」 posts is another account's
    folder = out / "bilibili" / "61610002"
    sub = _sub_with_posts(win, "https://space.bilibili.com/61610002", folder)
    win._relink_subscription(sub, "https://space.bilibili.com/72720003")
    keys, _follow = win._folder_owners("bilibili", str(folder))
    assert keys == [], keys


def test_a_relinked_collected_favourites_marks_its_owners_folder_with_no_account(win):
    """(folders-3) A 收藏夹 collected from another UP主 (the link's mid is not its owner): 修改链接 recorded the link's
    mid in the owner's v0.11 folder - that account's own uploads later went there.  The folder records the 收藏夹
    instead: the next 收藏夹's hint does not take it, the link's account gets its own folder, the owner's claim adds
    its id."""
    from cozone.engines import accounts

    out = Path(win.s.out_dir)
    owner = out / "bilibili" / "所有者UP"
    _sub_with_posts(win, "https://space.bilibili.com/64640004/favlist?fid=666", owner / "收藏_收藏甲",
                    name="所有者UP / 收藏_收藏甲")
    sub = win.subs.items[-1]
    win._relink_subscription(sub, "https://space.bilibili.com/75750005/favlist?fid=777")
    assert accounts.folder_keys(owner) == {"bilibili:list:fav:666"}
    spec = TaskSpec(url="https://space.bilibili.com/64640004", platform="bilibili", kind="profile", out_dir=str(out))
    assert accounts.author_folder(spec, "转藏者UP", "64640004") == out / "bilibili" / "转藏者UP"
    q = TaskSpec(url=sub.url, platform="bilibili", kind="collection", out_dir=str(out), folder_hint=sub.name)
    assert accounts.author_folder(q, "另一个UP", "86860006") == out / "bilibili" / "另一个UP"
    o = TaskSpec(url="https://space.bilibili.com/53530003", platform="bilibili", kind="profile", out_dir=str(out))
    assert accounts.author_folder(o, "所有者UP", "53530003") == owner
    assert accounts.folder_keys(owner) == {"bilibili:list:fav:666", "bilibili:53530003"}


def test_the_relink_question_says_what_happens_to_the_folders(win):
    """(folders-5 / ui-2) The question promised 「新链接的作品会下载到它自己的文件夹」 for every 抖音 / B站 / 微博 /
    小红书 link: not so for a 微博 /n/ link (nothing records an account), and 抖音 合集 ids were called 账号."""
    from cozone.gui import mw_subscriptions as MS

    sub, _ = win.subs.add("https://weibo.com/n/甲博主")
    win._relink_subscription(sub, "https://weibo.com/u/2222000002")
    assert win.asked and win.asked[-1] != MS.RELINK_ASK_ID.format(old="甲博主", new="2222000002")
    assert win.asked[-1] == MS.RELINK_ASK_NOID.format(old="甲博主", new="2222000002")
    ask = MS.SubscriptionsMixin._relink_ask
    assert ask("weibo", "profile", "甲博主", "2222000002") == MS.RELINK_ASK_NOID
    assert ask("weibo", "profile", "7777000007", "guanfanghao") == MS.RELINK_ASK_NEWNOID
    assert ask("douyin", "collection", "7234567890123456789", "7345678901234567890") == MS.RELINK_ASK_MIX
    assert ask("bilibili", "profile", "55550005", "66660006") == MS.RELINK_ASK_ID
    assert ask("x", "profile", "nasa", "esa") == MS.RELINK_ASK
    assert "昵称和原来的一样时共用" in MS.RELINK_ASK_ID and "账号" not in MS.RELINK_ASK_MIX.split("\n")[0]


# ====================================================================== the whole-list request (folders-4)
def _bv(i: int) -> str:
    return f"BV1aa4{i:05d}xx"


def test_the_whole_list_request_is_skipped_for_an_empty_folder_and_a_refusal_takes_nothing(og_tmp):
    """(folders-4) 最多 N 个 listed part of a 合集 that shares no video with the other folder its subscription's name
    named: the whole list was requested (up to 100+ pages) also for a folder without any video, and a refusal half-way
    took and marked that folder for good.  Now: no request for an empty folder; a refusal ends the run (rate limited)
    before a folder is taken or made."""
    from cozone.engines import accounts
    from cozone.engines.bilibili_engine import list_owner

    calls: list = []

    def refused() -> list:
        calls.append(1)
        raise RateLimitedError("B站风控暂时拦截了合集请求（-352）")

    items = [{"bvid": _bv(i)} for i in range(5)]
    empty = og_tmp / "empty"
    empty.mkdir()
    owns = list_owner(items, partial=True, more=refused)
    assert owns(empty) is False and calls == []
    parent = og_tmp / "dl" / "bilibili" / "UP"
    other = parent / "合集_合集乙"
    other.mkdir(parents=True)
    for i in range(10, 14):
        (other / f"20260101_{_bv(i)}_x.mp4").write_bytes(b"v")
    spec = TaskSpec(url="https://space.bilibili.com/1/lists/111?type=season", platform="bilibili", kind="collection",
                    out_dir=str(og_tmp / "dl"), folder_hint="UP / 合集_合集乙")
    with pytest.raises(RateLimitedError):
        accounts.list_folder(spec, parent, "合集_合集甲", list_id="season:111", owns=owns)
    assert calls == [1] and accounts.folder_keys(other) == frozenset() and not (parent / "合集_合集甲").exists()

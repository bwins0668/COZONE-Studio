"""v0.12 final review, fourth regression round: 「仍然继续」 on a drive that only has queued tasks, the folders a
修改链接 of a B站 收藏夹 marks, and a refused whole listing during the 合集 sibling search (one test per fix; ids in the
docstrings).

The scheduler runs without its loop thread (``_tick`` / ``_finish`` / ``go_on_disk`` are driven by hand, ``_run`` only
records), every drive answers from a dict (``drives``); no worker, no network.  The folder tests use the repo's own
claim code (``engines.accounts`` / ``bilibili_engine.list_owner``) and an offscreen MainWindow (修改链接).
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
    sched = _make_sched(monkeypatch)
    yield sched
    sched.shutdown()


def _make_sched(monkeypatch) -> S.Scheduler:
    """A scheduler without its loop thread whose starts are only recorded (``started``)."""
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: self.started.append(st.id))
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
    return sched


def _add(sched, i: int, platform: str = "bilibili") -> S.TaskState:
    url = {"bilibili": f"https://space.bilibili.com/{1000 + i}", "weibo": f"https://weibo.com/u/{1000 + i}"}[platform]
    return sched.add(TaskSpec(url=url, platform=platform, kind="profile", out_dir=sched.out["dir"],
                              options=TaskOptions(min_free_mb=int(sched.reserve["gb"] * 1024))))


def _running(sched, i: int, platform: str = "bilibili") -> S.TaskState:
    st = _add(sched, i, platform)
    st.status = S.RUNNING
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


# ====================================================================== 「仍然继续」 (scheduler-2)
def test_go_on_leaves_the_check_on_for_a_drive_that_only_has_queued_tasks(sch, drives):
    """(regr4 scheduler-2) D is short (its refused task runs its hourly retry, the notice is up), 下载目录 is changed
    to E (300 GB) and E was probed once; then 「仍然继续」.  E, which only has queued tasks, was seeded with all its
    free space as the room that "came back": 保留空间 stayed off on E for the session - E filled up below 保留空间
    with no wait and no notice.  E leaves 「仍然继续」 at the next pass again (as before), D keeps its seed."""
    drives["d"], drives["e"] = 3.2 * GB, 300 * GB
    sch.get_limits = lambda: (8, {"bilibili": 1, "weibo": 8})
    x = _running(sch, 0)
    _fail(sch, x, _refused(3.2, 1.8))                     # a file too big for 保留空间: an hourly wait, told
    assert len(sch.locals) == 1
    sch.clock.t += S.DISK_RETRY + 1
    _tick(sch)
    assert _wait(lambda: sch.started == [x.id]) and x.status == S.RUNNING
    sch.out["dir"] = "E:\\og"                             # 设置: 下载目录 -> E
    y = _add(sch, 1)                                      # (queued on E: bilibili runs one at a time)
    _tick(sch)
    d, e = TS.root_key("D:\\og"), TS.root_key("E:\\og")
    assert y.status == S.QUEUED and sch._probes.peek(("disk", e)) is not None
    assert sch.go_on_disk() == 0
    assert d in sch._disk_go and sch._disk_go_free[d] == int(3.2 * GB), "the short drive: as before"
    assert e not in sch._disk_go_free
    _tick(sch)
    assert e not in sch._disk_go, "E has 保留空间 + 1 GB free: 「仍然继续」 is over there"
    drives["e"] = 1 * GB
    z = _add(sch, 2, "weibo")
    _tick(sch)
    assert z.id not in sch.started and z.local_wait == "disk"
    assert sch.locals[-1] == ("disk", S.DISK_LOW_NOTICE.format(free="1 GB", reserve="2 GB", need="3 GB"))


# ====================================================================== the 合集 sibling search (folders-2)
def _bv(i: int) -> str:
    return f"BV1aa4{i:06d}"                             # (BV + 10 characters, as engines/bilibili_engine._BVID_RE)


def _videos(folder: Path, ids) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for i in ids:
        (folder / f"20260101_{_bv(i)}_x.mp4").write_bytes(b"v")
    return folder


def _season_spec(out: Path, hint: str = "") -> TaskSpec:
    return TaskSpec(url="https://space.bilibili.com/1/lists/111?type=season", platform="bilibili", kind="collection",
                    out_dir=str(out), folder_hint=hint)


def test_a_refused_whole_listing_never_fails_the_sibling_search_of_a_retitled_collection(og_tmp):
    """(regr4 folders-2) A 合集 retitled since v0.11, run with 最多 5 个: its old folder holds the five listed videos;
    other 合集 folders of the UP主 share none of them, so the whole list was listed to tell - refused, the run ended
    RATE_LIMITED, on every run, before the own folder was looked at.  Such a sibling is "not this one" now: the own
    folder is taken, the whole listing is asked once."""
    from cozone.engines import accounts
    from cozone.engines.bilibili_engine import list_owner

    calls: list = []

    def refused() -> list:
        calls.append(1)
        raise RateLimitedError("B站风控暂时拦截了合集请求（-352）")

    out = og_tmp / "dl"
    parent = out / "bilibili" / "UP"
    _videos(parent / "合集_A别的合集", range(100, 104))
    _videos(parent / "合集_B又一个合集", range(200, 204))
    old = _videos(parent / "合集_甲旧标题", range(5))
    owns = list_owner([{"bvid": _bv(i)} for i in range(5)], partial=True, more=refused)
    got = accounts.list_folder(_season_spec(out), parent, "合集_甲新标题", list_id="season:111", owns=owns)
    assert got == old and accounts.folder_keys(old) == {"bilibili:list:season:111"}
    assert calls == [1], "asked once, not once per folder"
    assert not (parent / "合集_甲新标题").exists()


def test_a_refused_whole_listing_lets_a_new_collection_make_its_own_folder(og_tmp):
    """(regr4 folders-2) A 合集 never downloaded before, 最多 5 个, the UP主 has another 合集's v0.11 folder: the
    refused whole listing ended every run (RATE_LIMITED) and nothing was ever downloaded.  It gets its own folder, as in
    v0.11; the other 合集's folder stays unmarked."""
    from cozone.engines import accounts
    from cozone.engines.bilibili_engine import list_owner

    def refused() -> list:
        raise RateLimitedError("B站风控暂时拦截了合集请求（-352）")

    out = og_tmp / "dl"
    parent = out / "bilibili" / "UP"
    other = _videos(parent / "合集_A别的合集", range(100, 104))
    owns = list_owner([{"bvid": _bv(i)} for i in range(5)], partial=True, more=refused)
    got = accounts.list_folder(_season_spec(out), parent, "合集_甲新标题", list_id="season:111", owns=owns)
    assert got == parent / "合集_甲新标题" and got.is_dir()
    assert accounts.folder_keys(got) == {"bilibili:list:season:111"} and accounts.folder_keys(other) == frozenset()
    # (the folder its subscription's name names still ends the run when the listing is refused: regr3 folders-4)
    hint = _season_spec(out, "UP / 合集_A别的合集")
    owns = list_owner([{"bvid": _bv(i)} for i in range(5)], partial=True, more=refused)
    with pytest.raises(RateLimitedError):
        accounts.list_folder(hint, parent, "合集_乙新标题", list_id="season:222", owns=owns)
    assert accounts.folder_keys(other) == frozenset() and not (parent / "合集_乙新标题").exists()


# ====================================================================== 修改链接 of a B站 收藏夹 (ui-1 / folders-1)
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
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def _sub_with_posts(w, url: str, folder: Path, name: str):
    """A v0.11-style subscription (automatic name) with three 「新」 posts in ``folder`` and no ``.og_account``."""
    sub, _ = w.subs.add(url)
    sub.name, sub.name_auto = name, True
    ids = [w.library.add_file(_jpg(folder / f"2026010{i + 1}_BV1xx411c7b{i}_1.jpg"), root=w.s.out_dir, new=True,
                              src=sub.key) for i in range(3)]
    assert all(i is not None for i in ids)
    return sub


def test_a_relinked_favourites_keeps_its_owners_folder_found_by_the_owners_account(win):
    """(regr4 ui-1 / folders-1) The UP主's own 收藏夹 and its profile are subscribed (v0.11 data, no ``.og_account``);
    修改链接 of the 收藏夹 to another UP主's 收藏夹 recorded only the 收藏夹 in the owner's folder: the profile, its
    owner renamed or its nickname not read this time, downloaded everything again into a new folder (and 「文件夹改名…」
    of that folder recorded nobody).  The folder records the owner's account as well; the new link's account still
    gets a folder of its own."""
    from cozone.engines import accounts

    out = Path(win.s.out_dir)
    owner = out / "bilibili" / "丙UP主"
    prof = _sub_with_posts(win, "https://space.bilibili.com/53530003", owner, "丙UP主")
    fav = _sub_with_posts(win, "https://space.bilibili.com/53530003/favlist?fid=666", owner / "收藏_丙的收藏",
                          "丙UP主 / 收藏_丙的收藏")
    win._relink_subscription(fav, "https://space.bilibili.com/75750005/favlist?fid=777")
    assert accounts.folder_keys(owner) == {"bilibili:list:fav:666", "bilibili:53530003"}
    spec = TaskSpec(url=prof.url, platform="bilibili", kind="profile", out_dir=str(out), folder_hint=prof.name)
    assert accounts.author_folder(spec, "丙UP主新名", "53530003") == owner, "renamed: found by the account"
    assert accounts.author_folder(spec, "53530003", "53530003") == owner, "nickname not read: found by the account"
    q = TaskSpec(url=fav.url, platform="bilibili", kind="collection", out_dir=str(out), folder_hint=fav.name)
    assert accounts.author_folder(q, "另一个UP", "75750005") == out / "bilibili" / "另一个UP"
    assert accounts.folder_keys(owner) == {"bilibili:list:fav:666", "bilibili:53530003"}
    # (then the profile is relinked to a third UP主: nothing more is recorded, the third one gets a folder of its own)
    win._relink_subscription(prof, "https://space.bilibili.com/86860006")
    assert accounts.folder_keys(owner) == {"bilibili:list:fav:666", "bilibili:53530003"}
    r = TaskSpec(url=prof.url, platform="bilibili", kind="profile", out_dir=str(out), folder_hint=prof.name)
    assert accounts.author_folder(r, "己UP主", "86860006") == out / "bilibili" / "己UP主"


def test_a_relinked_collected_favourites_records_the_owners_own_account_never_the_collectors(win):
    """(regr4 ui-1) A 收藏夹 the link's UP主 collected from another UP主 (saved under the owner's folder), the owner's
    profile subscribed as well: the owner's folder records the 收藏夹 and the owner's account - never the collector's
    (regr3 folders-3), whose own profile still gets its own folder."""
    from cozone.engines import accounts

    out = Path(win.s.out_dir)
    owner = out / "bilibili" / "所有者UP"
    _sub_with_posts(win, "https://space.bilibili.com/53530003", owner, "所有者UP")
    fav = _sub_with_posts(win, "https://space.bilibili.com/64640004/favlist?fid=666", owner / "收藏_收藏甲",
                          "所有者UP / 收藏_收藏甲")
    win._relink_subscription(fav, "https://space.bilibili.com/75750005/favlist?fid=777")
    assert accounts.folder_keys(owner) == {"bilibili:list:fav:666", "bilibili:53530003"}
    p = TaskSpec(url="https://space.bilibili.com/64640004", platform="bilibili", kind="profile", out_dir=str(out))
    assert accounts.author_folder(p, "转藏者UP", "64640004") == out / "bilibili" / "转藏者UP"
    o = TaskSpec(url="https://space.bilibili.com/53530003", platform="bilibili", kind="profile", out_dir=str(out),
                 folder_hint="所有者UP")
    assert accounts.author_folder(o, "所有者UP改名", "53530003") == owner


def test_a_favourites_relinked_to_its_own_play_all_link_marks_nothing(win):
    """(regr4 ui-1) favlist?fid=N -> medialist/detail/mlN is the same 收藏夹 (the question says 「同一个账号接着用原来的
    文件夹」): its owner's v0.11 folder recorded only the 收藏夹, so after the owner renamed the 收藏夹 itself (and the
    profile) downloaded everything again.  Nothing is recorded: the 收藏夹's next run takes its folder by its name."""
    from cozone.engines import accounts

    out = Path(win.s.out_dir)
    owner = out / "bilibili" / "收藏者辛"
    fav = _sub_with_posts(win, "https://space.bilibili.com/11110207/favlist?fid=9007", owner / "收藏_默认收藏夹",
                          "收藏者辛 / 收藏_默认收藏夹")
    win._relink_subscription(fav, "https://www.bilibili.com/medialist/detail/ml9007")
    assert fav.ident == "ml9007" and accounts.folder_keys(owner) == frozenset()
    spec = TaskSpec(url=fav.url, platform="bilibili", kind="collection", out_dir=str(out), folder_hint=fav.name)
    assert accounts.author_folder(spec, "收藏者辛新", "11110207") == owner
    assert accounts.folder_keys(owner) == {"bilibili:11110207"}


# ====================================================================== the band flag of a task (scheduler-3)
NET_DOWN = "网络不可用：ConnectionError: [Errno 11001] getaddrinfo failed"


def _band_wait_then_saved(sched, drives) -> S.TaskState:
    """X is refused a 2.6 GB file in the band (2.5 GB free, 保留空间 2 GB), the user makes the room the notice names,
    X starts again and saves that file (ok 1)."""
    drives["d"] = 2.5 * GB
    x = _running(sched, 0)
    _fail(sched, x, _refused(2.5, 2.6))
    assert x.local_wait == "disk" and x.band_need > 0
    drives["d"] = 4.8 * GB
    _tick(sched)
    assert _wait(lambda: sched.started == [x.id])
    x.ok = 1
    return x


def test_a_task_that_saved_its_band_file_is_not_held_for_it_by_a_later_band_wait(sch, drives):
    """(regr4 scheduler-3) X waited in the band for a 2.6 GB file, got the room, saved the file, then the network
    dropped: it kept its band flag, and the next band refusal of another task on its drive held it for 保留空间 +
    2.6 GB - room for a file it has (the notice asked for it too).  Only the new refusal's file is waited for."""
    x = _band_wait_then_saved(sch, drives)
    drives["d"] = 2.2 * GB
    sch._finish(x, [NET_DOWN], False, kind=ErrorKind.LOCAL, local="net")
    assert (x.status, x.local_wait, x.band_need) == (S.QUEUED, "net", 0)
    y = _running(sch, 1)
    _fail(sch, y, _refused(2.2, 0.3))
    assert x.id not in sch._disk_holds[TS.root_key("D:\\og")]["tasks"]
    assert sch.locals[-1] == ("disk", S.DISK_BAND_NOTICE.format(free="2.2 GB", reserve="2 GB", need="3 GB"))
    drives["d"] = 3.1 * GB
    _tick(sch)                                              # (the network is back, room for Y's file)
    assert _wait(lambda: sorted(sch.started) == sorted([x.id, x.id, y.id]))


def test_a_task_that_saved_its_band_file_keeps_no_band_flag_over_a_restart(sch, drives, monkeypatch):
    """(regr4 scheduler-3) The same, but the program quits while X still downloads after saving the file: tasks.json
    kept the flag, and after the restart a band refusal of another task held X for room for that file."""
    x = _band_wait_then_saved(sch, drives)
    sch.shutdown()
    saved = sch.snapshot()
    assert [d.get("band_need", 0) for d in saved if d["spec"]["url"] == x.spec.url] == [0]
    s2 = _make_sched(monkeypatch)
    try:
        for d in saved:
            s2.restore(TS.TaskState.from_dict(d))
        x2 = s2.tasks[x.id]
        assert (x2.status, x2.band_need) == (S.QUEUED, 0)
        drives["d"] = 2.3 * GB
        y = _running(s2, 1)
        _fail(s2, y, _refused(2.3, 0.4))
        assert x2.id not in s2._disk_holds[TS.root_key("D:\\og")]["tasks"]
    finally:
        s2.shutdown()


# ====================================================================== the texts (ui-2 / folders-3, ui-6, ui-9)
def test_the_relink_and_go_on_texts_say_what_happens(win):
    """(regr4 ui-2 / folders-3) 修改链接 of an 抖音 合集 to another author's 合集: the question promised a 合集
    folder of its own and said nothing about the author folder, where another author's 合集 is saved while it records
    nobody.
    (ui-6) The status line then said 「已换成新账号的链接」 for a 合集 / a link without an account id.  (ui-9)
    「仍然继续」 with nothing waiting did not mention the task running its hourly retry; a 保留空间 turned off read
    「已调小」."""
    from cozone.gui import mw_subscriptions as MS
    from cozone.gui import mw_tasks as MT

    last = MS.RELINK_ASK_MIX.split("\n")[-1]
    assert "账号" not in MS.RELINK_ASK_MIX.split("\n")[0] and "另一个作者的合集也会存进那个作者文件夹" in last
    sub, _ = win.subs.add("https://www.douyin.com/collection/7300000000000000001")
    status = win._relink_subscription(sub, "https://www.douyin.com/collection/7300000000000000002")
    assert win.asked[-1] == MS.RELINK_ASK_MIX.format(old="7300000000000000001", new="7300000000000000002")
    assert "已换成新链接：" in status and "新账号" not in status, status
    assert "排队中和正在重试的下载" in MT.GO_ON_NONE and "再次暂停" not in MT.GO_ON_NONE
    assert S.RESERVE_RESTART == "保留空间已调小或关闭：重新开始，按现在的设置下载"

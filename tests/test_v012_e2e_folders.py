"""v0.12 end-to-end: author folders, renames, lists, upgrade and rollback (G1 + G2 + G3 + G4 together), offline.

Every scenario runs the app's own chain: an offscreen MainWindow (subscriptions, batches, notices, the 订阅 and
已下载内容 windows) -> the real Scheduler -> the ``--worker`` subprocess it starts -> ``run_worker`` -> the B站 /
微博 / X engine -> ``engines.accounts`` (.og_account) / markers -> the library (AsyncIndexer, relocate).  Only the
platforms are fakes (tests/test_v012_e2e_sites.py: the worker children serve them from a JSON file and refuse any
other network).

* F1 an auto-named subscription whose author changes the nickname (B站, 微博): the next update downloads nothing,
  makes no folder, logs 「作者已改名为…」 and its batch is quiet (no balloon); a folder renamed by hand is used as well
  (「作者文件夹已改名为…」) and 重建索引 keeps the ★ and the 「新」
* F2 修改链接 of an X subscription in the 订阅 window -> the real ``relocate.rename_folder``: the folder and the library
  rows follow (★ / 标签 / 新 / 下载时间), the subscription keeps its records, the next run downloads nothing; refused
  while another X task runs, and when the new folder exists
* F3 two B站 合集 / 列表 of one UP主 and a 收藏夹: own subscriptions, own list folders and .og_account keys, own
  markers, run records and new counts; a cut in one list leaves the other alone; a changed title keeps the folder
* F6 「文件夹改名…」 in the library window, then a subscription update of that UP主: the renamed folder is used
* F4 / F5 (upgrade from real v0.11.0 data and rollback to it) are in tests/test_v012_e2e_upgrade.py
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

import test_v012_e2e_sites as SITES
from cozone import __version__
from cozone.core import relocate, trash
from cozone.core import scheduler as S
from cozone.core.scheduler import DONE, RUNNING
from cozone.core.settings import Settings
from cozone.engines import accounts
from cozone.engines.accounts import ACCOUNT_FILE
from cozone.engines.common import INCOMPLETE_FILE, IncompleteMarker
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

ROOT = SITES.ROOT
MID, UP = "528182630", "叨叨冯聊音乐"
UID, WB = "2803301701", "人民日报"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(pred, timeout: float = 30.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return pred()


def names(d: Path) -> list[str]:
    return sorted(p.name for p in Path(d).iterdir()) if Path(d).exists() else []


def media(d: Path) -> list[str]:
    return sorted(p.name for p in Path(d).iterdir() if p.is_file() and not p.name.startswith(".")) \
        if Path(d).exists() else []


def log_text(st) -> str:
    return "\n".join(str(m) for _ts, _lv, m in st.logs)


class World:
    """One offscreen MainWindow on its own %APPDATA% and download directory; its scheduler starts the real worker
    subprocess (``SITES.worker_command``) on the fake sites in ``site``."""

    def __init__(self, og_tmp: Path, appdir: Path, monkeypatch, code_root: Path = ROOT):
        self.tmp, self.appdir, self.mp = og_tmp, appdir, monkeypatch
        self.out = og_tmp / "dl"
        self.out.mkdir(parents=True, exist_ok=True)
        self.site = SITES.Site(og_tmp / "site.json")
        self.netlog = og_tmp / "net.txt"
        monkeypatch.setenv(SITES.SITE_ENV, str(self.site.path))
        monkeypatch.setenv(SITES.NETLOG_ENV, str(self.netlog))
        monkeypatch.setattr(S, "worker_command", lambda: (SITES.worker_command(code_root), None))
        # the scheduler's network probe (a DNS lookup) after a TRANSIENT failure: the network is up here
        monkeypatch.setattr(S, "net_reachable", lambda target: True)
        self.balloons: list[tuple[str, str]] = []
        self.w: MainWindow | None = None
        self._pushed = 0

    # ---------------------------------------------------------------- the window
    def settings(self, restore_tasks: bool = False) -> Settings:
        s = Settings.load()
        s.out_dir = str(self.out)
        s.restore_tasks = restore_tasks
        s.check_updates = False
        s.auto_retry = 0
        s.min_free_gb = 0.0                       # (保留空间: the test drive's free space plays no part)
        s.sleep = {p: 0.0 for p in s.sleep}
        s.captions = False
        s.sub_auto_hours = 0                      # updates are started by the test
        s.stop_on_existing = 3
        s.tray_notify = True
        # v0.16: not 「the first start after an upgrade」 - that start's one-time hint saves the whole in-memory
        # Settings, these test-only values included (mw_safety._my_platforms_hint; G4's own tests cover the hint)
        s.last_seen_version = __version__
        return s

    def start(self, restore_tasks: bool = False) -> MainWindow:
        w = MainWindow(self.settings(restore_tasks))
        self.mp.setattr(w, "_tray_message", lambda title, text, force=False: self.balloons.append((title, text)))
        idx = w._indexer
        if idx is not None:
            idx.retry_after = 0.01                # (the caption retry of a file without .txt: at once)
            real_push = idx.push

            def push(path, attempt=0, new=False, src=""):
                self._pushed += 1
                real_push(path, attempt, new, src)
            idx.push = push
        self.w = w
        return w

    def stop(self) -> None:
        w, self.w = self.w, None
        if w is None:
            return
        for name in ("_subs_dlg", "_lib_dlg"):
            dlg = getattr(w, name, None)
            if dlg is not None:
                dlg.close()
        QApplication.processEvents()
        w.hide()
        w._shutdown()                             # the app's own exit: scheduler, tasks.json, waits, indexer
        for t in (w._save_timer, w._status_timer):
            t.stop()
        if w.library is not None:
            w.library.close()

    # ---------------------------------------------------------------- running updates
    def update(self, subs, auto: bool = True, timeout: float = 90.0) -> list:
        """``update_subscriptions(subs, auto)`` (the timer / tray path for auto=True); waits until every task it
        queued is recorded, its batch settled and the library indexed."""
        w = self.w
        before = set(w.sched.tasks)
        w.update_subscriptions(list(subs), auto=auto)
        tasks = [t for i, t in list(w.sched.tasks.items()) if i not in before]
        assert tasks, w.notices.current
        self.wait(tasks, timeout)
        return tasks

    def wait(self, tasks, timeout: float = 90.0) -> None:
        w = self.w
        ids = {t.id for t in tasks}

        def settled() -> bool:
            return (all(not t.unfinished for t in tasks) and ids <= w._sub_done
                    and not any(b.ids & ids for b in w._batch_list()))
        assert pump(settled, timeout), [(t.spec.url, t.status, t.message) for t in tasks]
        self.settle_index()

    def settle_index(self, timeout: float = 20.0) -> None:
        idx = self.w._indexer
        if idx is None:
            return
        stable = [0]

        def quiet() -> bool:
            if idx.idle() and idx.processed + idx.errors >= self._pushed:
                stable[0] += 1
            else:
                stable[0] = 0
            return stable[0] >= 5
        assert pump(quiet, timeout), (idx.processed, idx.errors, self._pushed)

    def no_network(self) -> None:
        assert SITES.refused(self.netlog) == [], "a worker child tried to reach the network"


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    accounts._reset_for_tests()
    wd = World(og_tmp, fresh_appdata, monkeypatch)
    yield wd
    wd.stop()
    wd.no_network()
    accounts._reset_for_tests()


def history(w) -> str:
    return "\n".join(w.notices.history_lines())


def lib_state(lib) -> dict:
    """work id -> (folder name, ★, 标签, 新, 下载时间) of every post in the library."""
    out = {}
    for i in lib.item_ids():
        r = lib.row(i)
        out[r["work_id"]] = (Path(r["folder"]).name, bool(r["favorite"]), tuple(lib.tags_of(i)), bool(r["is_new"]),
                             r["added_at"])
    return out


def decorate(lib) -> list[int]:
    """★ on the first post, a 标签 on the second, the third seen (no longer 「新」)."""
    ids = sorted(lib.item_ids())
    lib.set_favorite(ids[0])
    lib.add_tags(ids[1], "收藏夹里那张")
    lib.mark_seen([ids[2]])
    return ids


class _Typed:
    """QInputDialog of the 订阅 window: the user types ``text`` and presses OK."""
    text = ""

    @staticmethod
    def getText(*a, **k):
        return _Typed.text, True


def relink_in_window(w, monkeypatch, sub, url: str) -> str:
    """修改链接… from the 订阅 window's right-click menu; returns the status line it shows."""
    from cozone.gui import subscriptions_dialog as sd

    monkeypatch.setattr(sd, "QInputDialog", _Typed)
    _Typed.text = url
    dlg = w._open_subscriptions()
    m = dlg.context_menu_for([sub])
    next(a for a in m.actions() if a.text() == sd.RELINK_ACTION).trigger()
    m.deleteLater()
    QApplication.processEvents()
    return dlg.status.text()


def library_rename(w, monkeypatch, author: str, new_name: str) -> tuple[bool, str]:
    """「文件夹改名…」 from the 已下载内容 window's right-click menu on a post of ``author``."""
    dlg = w._open_library()
    assert dlg.wait_idle(15)
    row = next(r for r in dlg.rows if r["author"] == author)
    monkeypatch.setattr(dlg, "_ask_folder_name", lambda current, note="": new_name)
    act = next(a for a in dlg.build_menu([row]).actions() if a.text() == "文件夹改名…")
    assert act.isEnabled()
    before = Path(row["folder"])
    act.trigger()
    QApplication.processEvents()
    renamed = not before.exists() and (before.parent / new_name).is_dir()
    return renamed, dlg.hint.text()


# ====================================================================== F1: the author changed the nickname
def test_f1_renamed_authors_next_update_fetches_nothing_and_stays_quiet(world):
    site = world.site
    site.bili_up(MID, UP, SITES.videos("f1-bili", 4))
    site.weibo_user(UID, WB, SITES.weibo_posts(3))
    w = world.start()
    bl, _ = w.subs.add(f"https://space.bilibili.com/{MID}")
    wb, _ = w.subs.add(f"https://weibo.com/u/{UID}")
    first = world.update([bl, wb])
    assert [t.status for t in first] == [DONE, DONE], [(t.status, t.message) for t in first]
    bdir, wdir = world.out / "bilibili" / UP, world.out / "weibo" / WB
    assert len(media(bdir)) == 4 and len(media(wdir)) == 3
    assert accounts.folder_keys(bdir) == {f"bilibili:{MID}"} and accounts.folder_keys(wdir) == {f"weibo:{UID}"}
    # the subscriptions took their names from the author folders (automatic names: the folder_hint from now on)
    assert (bl.name, bl.name_auto, wb.name, wb.name_auto) == (UP, True, WB, True)
    assert w.library.new_counts() == {bl.key: 4, wb.key: 3}
    assert len(world.balloons) == 1 and "7 条新作品" in world.balloons[0][1]
    posts_before = w.library.count()
    # both platforms now report a new nickname
    site.data["bilibili"]["ups"][MID]["name"] = UP + "改名了"
    site.data["weibo"]["users"][UID]["name"] = WB + "新名"
    site.save()
    world.balloons.clear()
    second = world.update([bl, wb])
    assert {t.spec.url: t.spec.folder_hint for t in second} == {bl.url: UP, wb.url: WB}
    assert [(t.status, t.ok) for t in second] == [(DONE, 0), (DONE, 0)], [t.message for t in second]
    assert all(t.skip > 0 for t in second)
    assert names(world.out / "bilibili") == [UP] and names(world.out / "weibo") == [WB], "no new author folder"
    bt, wt = (next(t for t in second if t.spec.url == s.url) for s in (bl, wb))
    assert f"作者已改名为 {UP}改名了，继续使用原文件夹 {UP}" in log_text(bt)
    assert f"作者已改名为 {WB}新名，继续使用原文件夹 {WB}" in log_text(wt)
    assert "停止获取更早的投稿" in log_text(bt), "the incremental stop worked in the original folder"
    # the run records: a clean run with nothing new; the names stay (the folder did not change)
    assert (bl.last_new, bl.last_outcome, bl.fail_streak, wb.last_new, wb.last_outcome) == (0, "ok", 0, 0, "ok")
    assert (bl.name, wb.name) == (UP, WB)
    # a quiet automatic batch: no balloon, one merged history line
    assert world.balloons == [], world.balloons
    assert MS.AUTO_QUIET.format(n=1) in history(w)
    assert w.library.count() == posts_before and w.library.new_counts() == {bl.key: 4, wb.key: 3}


def test_f1_a_folder_renamed_by_hand_is_used_and_rebuild_keeps_star_and_new(world):
    site = world.site
    site.bili_up(MID, UP, SITES.videos("f1-hand", 4))
    w = world.start()
    bl, _ = w.subs.add(f"https://space.bilibili.com/{MID}")
    world.update([bl])
    bdir = world.out / "bilibili" / UP
    lib = w.library
    starred = lib.item_ids()[0]
    lib.set_favorite(starred)
    lib.add_tags(starred, "好听")
    work = lib.row(starred)["work_id"]
    os.rename(bdir, world.out / "bilibili" / "我改的名字")          # in Explorer, between two updates
    (t,) = world.update([bl])
    assert (t.status, t.ok) == (DONE, 0) and t.skip > 0, t.message
    assert names(world.out / "bilibili") == ["我改的名字"], "the old name was not made again"
    assert "作者文件夹已改名为「我改的名字」，按账号继续使用" in log_text(t)
    assert "作者已改名为" not in log_text(t)
    assert world.balloons[1:] == [], "a quiet batch"
    # the subscription's automatic name follows the folder (the next folder_hint)
    assert (bl.name, bl.name_auto) == ("我改的名字", True)
    # 重建索引: the ★ / 标签 / 「新」 of the posts move to the renamed folder (G1 re-attach)
    r = lib.scan(world.out)
    assert r["reattached"] >= 1, r
    moved = next(i for i in lib.item_ids() if lib.row(i)["work_id"] == work)
    row = lib.row(moved)
    assert row["favorite"] and lib.tags_of(moved) == ["好听"] and Path(row["folder"]).name == "我改的名字"
    assert lib.new_counts() == {bl.key: 4}
    assert {Path(lib.row(i)["folder"]).name for i in lib.item_ids()} == {"我改的名字"}


# ====================================================================== F2: 修改链接 -> 文件夹改名 (G4 + G1)
def test_f2_relink_renames_the_folder_and_the_library_follows(world, monkeypatch):
    world.site.x_user("OldName", "摄影师", SITES.tweets(4))
    w = world.start()
    sub, _ = w.subs.add("https://x.com/OldName", "我关注的摄影师")
    w.subs.set_override([sub.key], True, False, 720)
    first = world.update([sub])
    assert first[0].status == DONE and first[0].ok == 4, first[0].message
    old_dir, new_dir = world.out / "x" / "OldName", world.out / "x" / "NewName"
    assert len(media(old_dir)) == 4 and (old_dir / INCOMPLETE_FILE).is_file()   # (syndication: only the newest)
    assert ACCOUNT_FILE not in names(old_dir), "X folders are found by the handle, never marked"
    lib = w.library
    decorate(lib)
    before = lib_state(lib)
    records = (sub.last_run, sub.last_new, sub.last_outcome, sub.fail_streak)
    assert lib.new_counts() == {"x:profile:oldname": 3}
    # the account changed its @name: the old handle answers no more
    del world.site.data["x"]["users"]["oldname"]
    world.site.x_user("NewName", "摄影师", SITES.tweets(4))
    asked: list[str] = []
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: asked.append(title) or True)
    status = relink_in_window(w, monkeypatch, sub, "https://x.com/NewName")
    assert asked == ["修改链接", "文件夹改名"], asked
    assert "已把文件夹「OldName」改名为「NewName」，资料库里 4 个作品跟着改好了" in status, status
    # (the posts this subscription brought, seen or not: they all keep it as their 来自订阅 source)
    assert MS.RELINK_NEW_MOVED.format(n=4) in status
    # the folder (with its marker), the library rows (★ / 标签 / 新 / 下载时间) and the 「新」 source moved
    assert not old_dir.exists() and len(media(new_dir)) == 4 and (new_dir / INCOMPLETE_FILE).is_file()
    assert lib_state(lib) == {k: ("NewName",) + v[1:] for k, v in before.items()}
    assert {lib.row(i)["author"] for i in lib.item_ids()} == {"NewName"}, "the library's author filter follows"
    assert lib.new_counts() == {"x:profile:newname": 3}
    # the subscription: new link, same name, own settings and run records
    assert (sub.key, sub.name, sub.images, sub.videos, sub.max_height) == (
        "x:profile:newname", "我关注的摄影师", True, False, 720)
    assert (sub.last_run, sub.last_new, sub.last_outcome, sub.fail_streak) == records and len(w.subs) == 1
    # the next update of the new handle downloads nothing
    world.balloons.clear()
    (t,) = world.update([sub])
    assert (t.status, t.ok, t.skip) == (DONE, 0, 4), t.message
    assert names(world.out / "x") == ["NewName"] and world.balloons == []
    assert lib_state(lib) == {k: ("NewName",) + v[1:] for k, v in before.items()}


def test_f2_relink_rename_carries_the_cached_thumbnails_like_the_library_rename(world, monkeypatch):
    """The library window's 「文件夹改名…」 and 「资料库改到新位置」 rename the cached thumbnails along
    (``thumbs.rename_cached``); the folder rename of 修改链接 must too, or every thumbnail of the account is made again
    (videos: one ffmpeg frame each) and the old ones stay in %APPDATA%\\OmniGrab\\thumbs."""
    from cozone.gui import thumbs as T

    world.site.x_user("OldName", "摄影师", SITES.tweets(2))
    w = world.start()
    sub, _ = w.subs.add("https://x.com/OldName")
    world.update([sub])
    old_dir, new_dir = world.out / "x" / "OldName", world.out / "x" / "NewName"
    files = media(old_dir)
    for n in files:                                    # the thumbnails the library window made
        T.cache_path(old_dir / n).parent.mkdir(parents=True, exist_ok=True)
        T.cache_path(old_dir / n).write_bytes(b"thumbnail")
    del world.site.data["x"]["users"]["oldname"]
    world.site.x_user("NewName", "摄影师", SITES.tweets(2))
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: True)
    status = relink_in_window(w, monkeypatch, sub, "https://x.com/NewName")
    assert "改名为「NewName」" in status and media(new_dir) == files, status
    assert [T.cache_path(new_dir / n).is_file() for n in files] == [True] * len(files), \
        "the cached thumbnails follow the renamed folder"
    assert not any(T.cache_path(old_dir / n).exists() for n in files)


def test_f2_folder_rename_refused_while_an_x_task_runs_or_when_the_new_folder_exists(world, monkeypatch):
    site = world.site
    site.x_user("OldName", "摄影师", SITES.tweets(3))
    site.x_user("BusyOne", "别人", SITES.tweets(2, start=10))
    site.x_user("Third", "第三位", SITES.tweets(2, start=20))
    w = world.start()
    sub, _ = w.subs.add("https://x.com/OldName")
    third, _ = w.subs.add("https://x.com/Third")
    world.update([sub, third])
    lib = w.library
    decorate(lib)
    old_dir, new_dir = world.out / "x" / "OldName", world.out / "x" / "NewName"
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: True)
    # 1) another X task is running and has not saved anything yet (its folder is unknown): refused, nothing moves
    release = world.tmp / "release"
    site.data["hold"]["x.com/BusyOne"] = str(release)
    site.save()
    busy, _ = w.subs.add("https://x.com/BusyOne")
    w.update_subscriptions([busy])
    (bt,) = [t for t in w.sched.tasks.values() if t.spec.url == busy.url]
    assert pump(lambda: bt.status == RUNNING and Path(str(release) + ".waiting").exists(), 30), bt.message
    assert relocate.running_tasks(w.sched) == [("x", "")]
    before = lib_state(lib)
    status = relink_in_window(w, monkeypatch, sub, "https://x.com/NewName")
    assert MS.RELINK_MOVED.format(name="NewName") in status, status
    assert "文件夹没有改名：有X / Twitter的下载任务正在运行" in status and "还不知道它会保存到哪个文件夹" in status
    assert "「文件夹改名…」把「OldName」改名为「NewName」" in status
    assert len(media(old_dir)) == 3 and not new_dir.exists() and lib_state(lib) == before
    assert sub.key == "x:profile:newname", "the link itself was changed"
    release.write_text("go", "utf-8")
    world.wait([bt])
    assert bt.status == DONE and bt.ok == 2, bt.message
    # the way out the message names: 已下载内容 -> 「文件夹改名…」, now that no X task runs
    del site.data["x"]["users"]["oldname"]
    site.x_user("NewName", "摄影师", SITES.tweets(3))
    before = lib_state(lib)
    ok, hint = library_rename(w, monkeypatch, "OldName", "NewName")
    assert ok and "改名为「NewName」" in hint and relocate.HANDLE_NOTE in hint, hint
    assert lib_state(lib) == {k: (("NewName",) + v[1:] if v[0] == "OldName" else v) for k, v in before.items()}
    (t,) = world.update([sub])
    assert (t.status, t.ok, t.skip) == (DONE, 0, 3), t.message
    # 2) the new account's folder exists already: 修改链接 leaves both folders alone ...
    fourth = world.out / "x" / "Fourth"
    fourth.mkdir()
    (fourth / "20260101_1999999999999999999_1.jpg").write_bytes(SITES.IMG)
    before = lib_state(lib)
    status = relink_in_window(w, monkeypatch, third, "https://x.com/Fourth")
    assert status.endswith(MS.FOLDER_EXISTS.format(old="Third", new="Fourth")), status
    assert len(media(world.out / "x" / "Third")) == 2 and media(fourth) == ["20260101_1999999999999999999_1.jpg"]
    # ... and so does the library's own 「文件夹改名…」 (the real rename_folder): nothing changes
    ok, hint = library_rename(w, monkeypatch, "Third", "Fourth")
    assert not ok and "目标文件夹已存在：Fourth" in hint, hint
    assert lib_state(lib) == before and len(media(world.out / "x" / "Third")) == 2


@pytest.mark.parametrize("case", ["auto-relink", "hand-relink-rename", "auto-relink-rename"])
def test_f2_relink_to_another_account_never_hands_it_the_old_folder(world, monkeypatch, case):
    """(final review regr2 folders-1) 修改链接… of a B站 subscription to another UP主 (another mid) while the old one's
    folder records no account yet (v0.11 data): the automatic name the subscription keeps (its next folder_hint) handed
    that folder to the new account, and a 「文件夹改名…」 after the relink recorded the new id in it (from the 「新」
    posts that moved to the new key) - two accounts in one folder, depending on state nobody sees and on the order of
    the steps.  The old folder records the old id at the relink now: the new account gets its own folder in every order,
    and the old account, subscribed again, downloads nothing."""
    a_mid, a_name, b_mid, b_name = "31310001", "甲UP主", "42420002", "乙UP主"
    site = world.site
    site.bili_up(a_mid, a_name, SITES.videos("r2f1A", 3))
    site.bili_up(b_mid, b_name, SITES.videos("r2f1B", 2))
    w = world.start()
    sub, _ = w.subs.add(f"https://space.bilibili.com/{a_mid}")
    (t0,) = world.update([sub])
    assert t0.ok == 3, t0.message
    plat = world.out / "bilibili"
    for f in world.out.rglob(ACCOUNT_FILE):                          # v0.11 data: no .og_account anywhere
        f.unlink()
    accounts._reset_for_tests()
    if case.startswith("hand"):
        w.subs.rename(sub.key, "我关注的UP")
    asked: list[str] = []
    monkeypatch.setattr(w, "_confirm_sub", lambda title, text: asked.append(text) or True)
    relink_in_window(w, monkeypatch, sub, f"https://space.bilibili.com/{b_mid}")
    assert sub.ident == b_mid and asked == [MS.RELINK_ASK_ID.format(old=a_mid, new=b_mid)]
    old = plat / a_name
    assert accounts.folder_keys(old) == {f"bilibili:{a_mid}"}, "the old folder records the old account"
    if case.endswith("rename"):
        ok, _hint = library_rename(w, monkeypatch, a_name, "甲的旧文件夹")
        old = plat / "甲的旧文件夹"
        assert ok and accounts.folder_keys(old) == {f"bilibili:{a_mid}"}, "never the new account's id"
    (t,) = world.update([sub])
    assert (t.ok, Path(t.folder).name) == (2, b_name), (t.folder, log_text(t))
    assert accounts.folder_keys(plat / b_name) == {f"bilibili:{b_mid}"} and len(media(old)) == 3
    sa, _ = w.subs.add(f"https://space.bilibili.com/{a_mid}")         # the old account subscribed again
    (ta,) = world.update([sa])
    assert (ta.ok, Path(ta.folder)) == (0, old), (ta.folder, log_text(ta))


# ====================================================================== F3: two lists of one UP主 and a 收藏夹
SEASON = f"https://space.bilibili.com/{MID}/lists/111?type=season"
SERIES = f"https://space.bilibili.com/{MID}/lists/222?type=series"
FAV = f"https://space.bilibili.com/{MID}/favlist?fid=444"


def test_f3_lists_of_one_up_keep_their_own_keys_folders_markers_and_records(world):
    site = world.site
    site.bili_up(MID, UP, SITES.videos("f3-up", 2))
    site.bili_list("seasons", "111", MID, "合集甲", SITES.videos("f3-s", 3))
    site.bili_list("series", "222", MID, "列表乙", SITES.videos("f3-l", 2))
    site.bili_list("favs", "444", MID, "收藏丙", SITES.videos("f3-f", 2))
    w = world.start()
    subs = [w.subs.add(u)[0] for u in (SEASON, SERIES, FAV)]
    keys = [s.key for s in subs]
    assert len(set(keys)) == 3 and keys[0] == f"bilibili:collection:{MID}:season:111", keys
    first = world.update(subs)
    assert len(first) == 3 and all(t.status == DONE for t in first), [t.message for t in first]
    up = world.out / "bilibili" / UP
    dirs = [up / "合集_合集甲", up / "列表_列表乙", up / "收藏_收藏丙"]
    assert [len(media(d)) for d in dirs] == [3, 2, 2] and names(up) == sorted([ACCOUNT_FILE] + [d.name for d in dirs])
    assert accounts.folder_keys(up) == {f"bilibili:{MID}"}
    assert [accounts.folder_keys(d) for d in dirs] == [{"bilibili:list:season:111"}, {"bilibili:list:series:222"},
                                                       {"bilibili:list:fav:444"}]
    assert [s.name for s in subs] == [f"{UP} / {d.name}" for d in dirs] and all(s.name_auto for s in subs)
    assert w.library.new_counts() == dict(zip(keys, (3, 2, 2), strict=True))
    assert [s.last_new for s in subs] == [3, 2, 2]
    # new videos: one at the end of 合集甲 (the UP's own order), two on top of 列表乙 (newest first); yt-dlp breaks in
    # both lists after some videos were checked or saved - each with its own error
    site.data["bilibili"]["seasons"]["111"]["videos"].append(SITES.videos("f3-s", 1, start=3)[0])
    site.data["bilibili"]["series"]["222"]["videos"][:0] = SITES.videos("f3-l", 2, start=2)
    site.data["bilibili"]["crash"] = {SITES.bvid("f3-s", 3): "yt-dlp 内部错误（合集甲）",
                                      SITES.bvid("f3-l", 2): "yt-dlp 内部错误（列表乙）"}
    site.save()
    w.sched.set_paused(True)
    assert w.update_subscriptions(subs, auto=True) == (3, 0), "no list is a duplicate of another (per-URL keys)"
    queued = {t.spec.url: t for t in w.sched.tasks.values() if t.unfinished}
    assert {w.sched.find_active(s.url).id for s in subs} == {queued[s.url].id for s in subs}
    w.sched.set_paused(False)
    world.wait(list(queued.values()))
    for s, d, why in ((subs[0], dirs[0], "合集甲"), (subs[1], dirs[1], "列表乙")):
        t = queued[s.url]
        assert t.status == DONE and f"yt-dlp 内部错误（{why}）" in t.message, t.message
        st = IncompleteMarker(d).read()
        assert st["kind"] == "interrupted" and why in st["reason"], (d.name, st)
    assert not any((d / INCOMPLETE_FILE).exists() for d in (up, dirs[2])), "the 收藏夹 and the UP folder: none"
    assert [len(media(d)) for d in dirs] == [3, 3, 2]
    assert [s.last_new for s in subs] == [0, 1, 0]
    assert w.library.new_counts() == dict(zip(keys, (3, 3, 2), strict=True))
    # yt-dlp works again for 合集甲 only, and only 合集甲 is updated: it gets its video and loses its marker; 列表乙's
    # marker stays exactly as it was
    marker_b = (dirs[1] / INCOMPLETE_FILE).read_bytes()
    del site.data["bilibili"]["crash"][SITES.bvid("f3-s", 3)]
    site.save()
    (ta,) = world.update([subs[0]])
    assert ta.ok == 1 and not (dirs[0] / INCOMPLETE_FILE).exists() and len(media(dirs[0])) == 4, ta.message
    assert (dirs[1] / INCOMPLETE_FILE).read_bytes() == marker_b
    # ... then every list: 列表乙 fetches the video it missed and clears its own marker
    site.data["bilibili"]["crash"] = {}
    site.save()
    third = {t.spec.url: t for t in world.update(subs)}
    assert [third[s.url].ok for s in subs] == [0, 1, 0] and not (dirs[1] / INCOMPLETE_FILE).exists()
    assert [len(media(d)) for d in dirs] == [4, 4, 2]
    assert [s.last_new for s in subs] == [0, 1, 0]
    assert w.library.new_counts() == dict(zip(keys, (4, 4, 2), strict=True))
    # the UP renames 合集甲: the subscription keeps its folder (found by the list id), nothing is fetched again
    site.data["bilibili"]["seasons"]["111"]["title"] = "合集甲（新版）"
    site.save()
    (t,) = world.update([subs[0]])
    assert (t.status, t.ok) == (DONE, 0) and t.skip == 4, t.message
    assert "合集 / 列表标题已改为「合集_合集甲（新版）」，继续使用原文件夹 合集_合集甲" in log_text(t)
    assert names(up) == sorted([ACCOUNT_FILE] + [d.name for d in dirs])
    assert subs[0].name == f"{UP} / 合集_合集甲" and t.spec.folder_hint == f"{UP} / 合集_合集甲"


# ====================================================================== F6: 文件夹改名… then a subscription update
def test_f6_library_folder_rename_then_the_update_uses_the_renamed_folder(world, monkeypatch):
    world.site.bili_up(MID, UP, SITES.videos("f6", 4))
    w = world.start()
    sub, _ = w.subs.add(f"https://space.bilibili.com/{MID}")
    world.update([sub])
    lib = w.library
    # one work deleted from the library window to the recycle bin (a fake bin: the file is moved aside)
    bin_dir = world.tmp / "bin"
    bin_dir.mkdir()

    def fake_bin(paths):
        for p in paths:
            os.replace(p, bin_dir / os.path.basename(p))
        return 0
    monkeypatch.setattr(trash, "_shell_recycle", fake_bin)
    monkeypatch.setattr(trash, "recycle_guard", lambda path, size=None, _cache=None: None)
    dlg = w._open_library()
    assert dlg.wait_idle(15)
    gone = next(r for r in dlg.rows if r["author"] == UP)
    assert dlg.delete_selected([gone], confirm=False) and pump(lambda: dlg._op is None, 20)
    assert len(names(bin_dir)) == 1 and len(media(world.out / "bilibili" / UP)) == 3
    decorate(lib)
    before = lib_state(lib)
    ok, hint = library_rename(w, monkeypatch, UP, "我最爱的UP")
    assert ok and f"已把文件夹「{UP}」改名为「我最爱的UP」，资料库里 3 个作品跟着改好了" in hint, hint
    mine = world.out / "bilibili" / "我最爱的UP"
    assert accounts.folder_keys(mine) == {f"bilibili:{MID}"}
    assert lib_state(lib) == {k: ("我最爱的UP",) + v[1:] for k, v in before.items()}
    world.balloons.clear()
    (t,) = world.update([sub])
    assert (t.status, t.ok) == (DONE, 0) and t.skip > 0, t.message
    assert "作者文件夹已改名为「我最爱的UP」，按账号继续使用" in log_text(t) and "作者已改名为" not in log_text(t)
    assert names(world.out / "bilibili") == ["我最爱的UP"] and world.balloons == []
    # the deleted work stays away (its record moved with the folder) and the library is as it was
    assert len(media(mine)) == 3 and not any(gone["work_id"] in n for n in media(mine))
    assert [gone["work_id"] in n for r in trash.deleted_records([str(mine)]) for n in r["names"]] == [True]
    assert lib_state(lib) == {k: ("我最爱的UP",) + v[1:] for k, v in before.items()}
    assert (sub.name, sub.last_new) == ("我最爱的UP", 0)


def library_rename_noted(w, monkeypatch, author: str, new_name: str) -> tuple[bool, str, str]:
    """``library_rename`` that also returns the note the question showed ('' = none)."""
    notes: list = []
    dlg = w._open_library()
    assert dlg.wait_idle(15)
    row = next(r for r in dlg.rows if r["author"] == author)
    monkeypatch.setattr(dlg, "_ask_folder_name", lambda current, note="": notes.append(note) or new_name)
    before = Path(row["folder"])
    next(a for a in dlg.build_menu([row]).actions() if a.text() == "文件夹改名…").trigger()
    QApplication.processEvents()
    return not before.exists() and (before.parent / new_name).is_dir(), dlg.hint.text(), "".join(notes)


def test_f7_folders_no_v012_update_marked_yet_keep_their_downloads_after_a_library_rename(world, monkeypatch):
    """(final review: downloads-2 / upgrade-3 / ux-1) 「文件夹改名…」 of v0.11 folders (no ``.og_account``) before
    v0.12 updated them: the accounts of the subscriptions that live there are recorded first (the B站 UP主 by its
    「新」 posts and its automatic name, the 微博 author - updated by hand, no 「新」 - by its automatic name) and their
    automatic names follow; a B站 list folder (its v0.11 name may be another list's) keeps no list id but its
    subscription's name follows, and the update checks the folder's videos.  The next update downloads nothing - the
    deleted work does not come back - and makes no folder of the old names (it used to download everything again)."""
    from cozone.gui import library_dialog as LD

    site = world.site
    site.bili_up(MID, UP, SITES.videos("f7-up", 4))
    site.bili_list("seasons", "111", MID, "合集甲", SITES.videos("f7-s", 3))
    site.weibo_user(UID, WB, SITES.weibo_posts(3))
    w = world.start()
    up_sub, _ = w.subs.add(f"https://space.bilibili.com/{MID}")
    season, _ = w.subs.add(SEASON)
    wb, _ = w.subs.add(f"https://weibo.com/u/{UID}")
    world.update([up_sub])                                     # automatic: its posts are 「新」 from this subscription
    world.update([season, wb], auto=False)                     # by hand: no 「新」
    assert (up_sub.name, season.name, wb.name) == (UP, f"{UP} / 合集_合集甲", WB)
    # what v0.11 leaves: the same folders, no .og_account anywhere
    for f in world.out.rglob(ACCOUNT_FILE):
        f.unlink()
    accounts._reset_for_tests()
    # one work of the UP主 deleted from the library window (a fake recycle bin)
    bin_dir = world.tmp / "bin"
    bin_dir.mkdir()

    def fake_bin(paths):
        for p in paths:
            os.replace(p, bin_dir / os.path.basename(p))
        return 0
    monkeypatch.setattr(trash, "_shell_recycle", fake_bin)
    monkeypatch.setattr(trash, "recycle_guard", lambda path, size=None, _cache=None: None)
    dlg = w._open_library()
    assert dlg.wait_idle(15)
    gone = next(r for r in dlg.rows if r["author"] == UP)
    assert dlg.delete_selected([gone], confirm=False) and pump(lambda: dlg._op is None, 20)
    # the renames: nobody is warned (the owners are known), the accounts are recorded first
    ok, hint, note = library_rename_noted(w, monkeypatch, UP, "叨叨冯")
    assert ok and note == "" and "改名为「叨叨冯」" in hint and LD.UNMARKED_TAIL not in hint, (hint, note)
    up = world.out / "bilibili" / "叨叨冯"
    assert accounts.folder_keys(up) == {f"bilibili:{MID}"} and accounts.recorded_name(up, f"bilibili:{MID}") == UP
    ok, hint, note = library_rename_noted(w, monkeypatch, WB, "我的人民日报")
    assert ok and note == "" and accounts.folder_keys(world.out / "weibo" / "我的人民日报") == {f"weibo:{UID}"}
    ok, hint, note = library_rename_noted(w, monkeypatch, "合集_合集甲", "我的合集")
    assert ok and note == "" and accounts.folder_keys(up / "我的合集") == frozenset(), "(no list id for a B站 list)"
    # the automatic names follow the renamed folders (the next folder_hint)
    assert (up_sub.name, season.name, wb.name) == ("叨叨冯", "叨叨冯 / 我的合集", "我的人民日报")
    world.balloons.clear()
    tasks = {t.spec.url: t for t in world.update([up_sub, season, wb])}
    for t in tasks.values():
        assert (t.status, t.ok) == (DONE, 0) and t.skip > 0, (t.spec.url, t.message, log_text(t))
    assert "作者文件夹已改名为「叨叨冯」，按账号继续使用" in log_text(tasks[up_sub.url])
    assert "作者文件夹已改名为「我的人民日报」，按账号继续使用" in log_text(tasks[wb.url])
    assert "按订阅名称认回原来的合集文件夹：我的合集" in log_text(tasks[season.url])
    assert names(world.out / "bilibili") == ["叨叨冯"] and names(world.out / "weibo") == ["我的人民日报"]
    assert sorted(n for n in names(up) if (up / n).is_dir()) == ["我的合集"]
    assert accounts.folder_keys(up / "我的合集") == {"bilibili:list:season:111"}
    assert len(media(up)) == 3 and not any(gone["work_id"] in n for n in media(up)), "the deleted work stays away"
    assert world.balloons == [], world.balloons


def test_f7_an_unmarked_folder_nobody_lives_in_says_the_next_download_starts_anew(world, monkeypatch):
    """The same rename of a v0.11 folder no subscription uses: the question and the result say that the next
    download of it makes a new folder and downloads everything again (it used to say nothing)."""
    from cozone.gui import library_dialog as LD

    world.site.bili_up(MID, UP, SITES.videos("f7-none", 2))
    w = world.start()
    sub, _ = w.subs.add(f"https://space.bilibili.com/{MID}")
    world.update([sub])
    for f in world.out.rglob(ACCOUNT_FILE):
        f.unlink()
    w.subs.remove([sub.key])                                   # (its 「新」 posts name no subscription now)
    ok, hint, note = library_rename_noted(w, monkeypatch, UP, "别人的名字")
    assert ok and note == LD.UNMARKED_NOTE and hint.endswith(LD.UNMARKED_TAIL), (hint, note)
    assert accounts.folder_keys(world.out / "bilibili" / "别人的名字") == frozenset()


def test_f7_renaming_a_v011_list_folder_never_hands_it_to_another_list(world, monkeypatch):
    """(final review folders-1) v0.11 keyed every list of one UP主 alike: 列表B subscribed and updated automatically,
    removed, 合集A subscribed instead - at the v0.12 start the key migration gives 列表B's 「新」 posts to 合集A.
    「文件夹改名…」 of the unmarked 列表_列表B then recorded 合集A's id in it, and 合集A's next update downloaded the
    whole 合集 again into the renamed 列表 folder.  Now no B站 list id is recorded from 「新」 posts: the question
    warns, and 合集A keeps its own folder (nothing downloaded)."""
    from cozone.gui import library_dialog as LD

    site = world.site
    site.bili_up(MID, UP, SITES.videos("f7w-up", 1))
    site.bili_list("seasons", "111", MID, "合集A", SITES.videos("f7w-s", 3))
    site.bili_list("series", "222", MID, "列表B", SITES.videos("f7w-l", 2))
    w = world.start()
    lb, _ = w.subs.add(SERIES)
    world.update([lb])                                          # automatic: its posts are 「新」 from it
    lb_key = lb.key
    w.subs.remove([lb_key])
    la, _ = w.subs.add(SEASON)
    world.update([la])
    for f in world.out.rglob(ACCOUNT_FILE):                     # what v0.11 leaves: no .og_account
        f.unlink()
    accounts._reset_for_tests()
    assert w.library.rename_src(lb_key, la.key) == 2            # (the key migration: one list subscription left)
    up = world.out / "bilibili" / UP
    assert w.library.sources_in(str(up / "列表_列表B")) == [la.key]
    ok, hint, note = library_rename_noted(w, monkeypatch, "列表_列表B", "列表_我的B")
    assert ok and note == LD.UNMARKED_NOTE and hint.endswith(LD.UNMARKED_TAIL), (hint, note)
    assert accounts.folder_keys(up / "列表_我的B") == frozenset(), "another list's id recorded in the 列表 folder"
    assert la.name == f"{UP} / 合集_合集A"
    (t,) = world.update([la])
    assert (t.status, t.ok) == (DONE, 0) and Path(t.folder).name == "合集_合集A", (t.message, log_text(t))
    assert accounts.folder_keys(up / "合集_合集A") == {"bilibili:list:season:111"}
    assert len(media(up / "列表_我的B")) == 2 and la.name == f"{UP} / 合集_合集A"


def test_f7_a_list_task_without_the_up_name_never_takes_the_up_from_its_v011_folder(world):
    """(final review downloads-1) A B站 合集 subscribed under a typed name (no folder_hint) whose run cannot read the
    UP主's name card (412): its folder bilibili/<mid> stays unmarked, so the next update of the UP主's profile uses
    the unmarked v0.11 nickname folder and downloads nothing (the <mid> folder used to be marked and found first: the
    whole UP主 was downloaded again into it)."""
    site = world.site
    up = site.bili_up(MID, UP, SITES.videos("f7d-up", 4))
    site.bili_list("seasons", "111", MID, "合集甲", SITES.videos("f7d-s", 2))
    w = world.start()
    prof, _ = w.subs.add(f"https://space.bilibili.com/{MID}")
    world.update([prof])
    for f in world.out.rglob(ACCOUNT_FILE):                    # what v0.11 leaves: no .og_account
        f.unlink()
    accounts._reset_for_tests()
    up["card_code"] = -412
    site.save()
    lst, _ = w.subs.add(SEASON, "我订的合集")                   # a typed name: no folder_hint
    (t,) = world.update([lst])
    assert (t.status, t.ok) == (DONE, 2) and t.spec.folder_hint == "", t.message
    idf = world.out / "bilibili" / MID
    assert idf.is_dir() and accounts.folder_keys(idf) == frozenset(), "the id stands in for the name: no mark"
    del up["card_code"]
    site.save()
    (t,) = world.update([prof])
    assert (t.status, t.ok) == (DONE, 0) and t.skip > 0, (t.message, log_text(t))
    assert accounts.folder_keys(world.out / "bilibili" / UP) == {f"bilibili:{MID}"}
    assert accounts.folder_keys(idf) == frozenset() and len(media(world.out / "bilibili" / UP)) == 4
    assert "作者已改名为" not in log_text(t)


def test_f6_a_list_folder_renamed_in_the_library_is_kept_by_its_list_id(world, monkeypatch):
    world.site.bili_up(MID, UP, SITES.videos("f6l-up", 1))
    world.site.bili_list("seasons", "111", MID, "合集甲", SITES.videos("f6l", 3))
    w = world.start()
    sub, _ = w.subs.add(SEASON)
    world.update([sub])
    up = world.out / "bilibili" / UP
    before = lib_state(w.library)
    ok, hint = library_rename(w, monkeypatch, "合集_合集甲", "我的合集")
    assert ok and "已把文件夹「合集_合集甲」改名为「我的合集」，资料库里 3 个作品跟着改好了" in hint, hint
    (t,) = world.update([sub])
    assert (t.status, t.ok, t.skip) == (DONE, 0, 3), t.message
    assert "合集 / 列表文件夹已改名为「我的合集」，按合集 id 继续使用" in log_text(t)
    assert names(up) == sorted([ACCOUNT_FILE, "我的合集"]) and world.balloons[1:] == []
    assert accounts.folder_keys(up / "我的合集") == {"bilibili:list:season:111"}
    assert lib_state(w.library) == {k: ("我的合集",) + v[1:] for k, v in before.items()}
    assert sub.name == f"{UP} / 我的合集", "the automatic name (the next folder_hint) follows the folder"

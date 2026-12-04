"""v0.13 end to end, library side: G1 / G2 / G3 together through the app's own chain - an offscreen MainWindow (the
input box, subscriptions, the 已下载内容 window, 大图浏览, 一键恢复) -> the real Scheduler -> the ``--worker``
subprocess -> the B站 / X / Threads engines -> the library (AsyncIndexer, 重复作品, 删除到回收站, 已删除的作品,
core.userdata).  Only the platforms are fakes (tests/test_v012_e2e_sites.py plus tests/test_v013_e2e_lib_sites.py:
real picture / video bytes, quote tweets, Threads); the recycle bin is the moving fake of tests/test_trash.py; nothing
opens a real program.

* L1 a pasted B站 图文 with a 4000x3000 original (EXIF orientation 6) and a live photo (a real MP4): the library finds
  its 文案, 大图浏览 shows the still and its ``_live.mp4`` as one page that plays, Z is 1:1 at the original's size
  (upright), F11 hides the panel and Esc leaves fullscreen before it closes
* L2 a pasted X quote tweet / Threads quote post (photo and video) of author A quoting author B, whose folder an
  auto-named subscription uses: A's own media go to A's folder, the quoted ones are B's files already (nothing new
  written, 「重复作品」 shows no group); deleted from the library window, the quoted work stays away when the quote is
  pasted again (「被引用 / 转发的原作之前已删除…」 once, .og_deleted.txt and 已删除的作品 unchanged)
* L3 ★ / 标签 on B站 图文, a live-photo post and a quoted post -> the daily snapshot -> library.db damaged -> start ->
  一键恢复: they come back on exactly those posts (a copy elsewhere is not touched); 整理 → 导出 / 导入 to another
  download folder keeps them too
"""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import test_v012_e2e_sites as SITES
import test_v013_e2e_lib_sites as LS
from cozone.core import scheduler as S
from cozone.core.scheduler import DONE
from cozone.engines import accounts, common
from cozone.gui import viewer as V
from test_v012_e2e_folders import World, log_text, media
from test_viewer import _image, make_mp4, with_exif_orientation
from tests import qt_helpers

MID, UP = "528182630", "叨叨冯聊音乐"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    accounts._reset_for_tests()
    wd = World(og_tmp, fresh_appdata, monkeypatch)
    monkeypatch.setattr(S, "worker_command", lambda: (LS.worker_command(), None))
    yield wd
    wd.stop()
    wd.no_network()
    accounts._reset_for_tests()


@pytest.fixture()
def no_programs(monkeypatch):
    """What would have been opened with the system program (nothing is launched)."""
    calls: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", staticmethod(lambda url: calls.append(url.toLocalFile()) or True))
    return calls


def pump(pred, timeout: float = 30.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return pred()


def paste(world, urls: list[str], captions: bool = True, timeout: float = 120.0) -> list:
    """The links pasted into the input box, then 开始下载 (``_add_tasks``, the user's path) -> the tasks, finished and
    their files indexed."""
    w = world.w
    before = dict(w.sched.tasks)
    from cozone.core.router import classify

    wanted = {classify(url).url for url in urls}
    reused = {tid for tid, task in before.items() if task.status == DONE and task.spec.url in wanted}
    w.input.setPlainText("\n".join(urls))
    w.cb_img.setChecked(True)
    w.cb_vid.setChecked(True)
    w.cb_captions.setChecked(captions)
    commands = []
    original_command = S.worker_command
    with world.mp.context() as patch:
        def command():
            commands.append(True)
            return original_command()

        patch.setattr(S, 'worker_command', command)
        w._add_tasks()
        tasks = [t for i, t in list(w.sched.tasks.items()) if i not in before or i in reused]
        assert len(tasks) == len(urls), (urls, w.notices.current)
        assert {t.id for t in tasks if t.id in before} == reused
        assert all(w.sched.tasks[tid] is before[tid] for tid in reused), 'repaste retries the same task object and ID'
        assert pump(lambda: len(commands) == len(urls) and all(not t.unfinished for t in tasks), timeout), [
            (t.spec.url, t.message) for t in tasks]
        assert len(commands) == len(urls), 'every paste/retry must execute its real isolated worker'
    world.settle_index()
    return tasks


def stem(post: dict) -> str:
    return f"{common.day_str(post['pubdate'])}_{post['id']}"


def _key(v: V.ViewerDialog, key, settle: bool = True) -> None:
    QTest.keyClick(v.canvas, key)
    QApplication.processEvents()
    if settle:
        assert v.decoder.wait_idle(15)
        QApplication.processEvents()


def _in_app_playback(monkeypatch, appdir: Path) -> None:
    """In-app playback on (QtMultimedia probed afresh), muted through ui_state.ini (no sound in a test run)."""
    monkeypatch.setattr(V, "_MM", None)
    if V.multimedia() is None:
        pytest.skip("this PySide6 has no QtMultimedia")
    st = QSettings(str(appdir / V.UI_STATE_FILE), QSettings.IniFormat)
    st.setValue("viewer/muted", True)
    st.sync()


# ====================================================================== L1: 图文 in the library and 大图浏览
L1_TEXT = "雪山日出 实况照片 原图 4000x3000"
L1_OTHER = "城市夜景 两张图"


def test_l1_a_pasted_opus_with_a_big_original_and_a_live_photo_in_the_library_and_the_viewer(
        world, og_tmp, fresh_appdata, monkeypatch, no_programs):
    """A pasted 图文 (G1's single link) whose first picture is a 4000x3000 original with EXIF orientation 6 and whose
    second one is a live photo (a real H.264 MP4 as ``_live.mp4``), and another 图文: the worker saves the bytes as
    served, the main window indexes them with the 文案; in 已下载内容 the search finds each by its 文案, and a
    double-click opens 大图浏览 (G3): the still and its motion part are one page whose video plays (muted, in a loop),
    Z shows the original 1:1 at 3000x4000 (read_image_full, upright), F11 hides the side panel, Esc leaves fullscreen
    first and closes on the second press."""
    _in_app_playback(monkeypatch, fresh_appdata)
    site = world.site
    site.bili_up(MID, UP, [])
    post, other = SITES.opus_posts("e2e-l1", 2, pics=2, live=1)
    post["text"], other["text"] = L1_TEXT, L1_OTHER
    other["pics"] = other["pics"][:1]
    site.bili_opus(MID, [post, other])
    oid = post["id"]
    src = og_tmp / "src"
    big = with_exif_orientation(_image(src / "big.jpg", 4000, 3000, "#cc3333", left="#2244ee"), 6)
    still = _image(src / "still.jpg", 320, 240, "#33aa66")
    live = make_mp4(src / "live.mp4", seconds=1.5)
    site.data["media"] = {f"/bfs/new_dyn/{oid}_0.jpg": str(big), f"/bfs/new_dyn/{oid}_1.jpg": str(still),
                          f"/live/{oid}_1.mp4": str(live)}
    site.save()
    w = world.start()
    tasks = paste(world, [f"https://www.bilibili.com/opus/{oid}", f"https://www.bilibili.com/opus/{other['id']}"])
    assert [t.status for t in tasks] == [DONE, DONE], [(t.message, log_text(t)) for t in tasks]
    assert [(t.ok, t.fail) for t in tasks] == [(3, 0), (1, 0)], [t.message for t in tasks]
    folder = world.out / "bilibili" / UP
    s, s2 = stem(post), stem(other)
    assert media(folder) == sorted([f"{s}.txt", f"{s}_1.jpg", f"{s}_2.jpg", f"{s}_2_live.mp4",
                                    f"{s2}.txt", f"{s2}_1.jpg"])
    for name, raw in ((f"{s}_1.jpg", big), (f"{s}_2.jpg", still), (f"{s}_2_live.mp4", live)):
        assert (folder / name).read_bytes() == raw.read_bytes(), f"{name}: the bytes as served"
    lib = w.library
    rows = {lib.row(i)["work_id"]: lib.row(i) for i in lib.item_ids()}
    assert set(rows) == {oid, other["id"]}
    assert L1_TEXT in rows[oid]["caption"] and rows[oid]["url"] == f"https://www.bilibili.com/opus/{oid}"
    # 已下载内容: the search finds the 图文 by its 文案
    dlg = w._open_library()
    assert dlg is not None and dlg.wait_idle(10) and len(dlg.rows) == 2
    for text, want in (("夜景", other["id"]), ("雪山日出", oid)):
        dlg.search.setText(text)
        assert pump(lambda want=want: not dlg._search_timer.isActive() and not dlg.busy
                    and [r["work_id"] for r in dlg.rows] == [want], 10), (text, [r["work_id"] for r in dlg.rows])
    # a double-click on the post: 大图浏览
    dlg.grid.doubleClicked.emit(dlg.grid.model().index(0, 0))
    v = dlg.viewer
    assert v is not None and v.row["work_id"] == oid
    v.resize(1000, 700)
    v.activateWindow()
    QApplication.processEvents()
    assert v.decoder.wait_idle(15)
    QApplication.processEvents()
    assert [Path(p["path"]).name for p in v.pages] == [f"{s}_1.jpg", f"{s}_2.jpg"], "the motion part is no page"
    assert v.pages[0]["live"] is None and Path(v.pages[1]["live"]).name == f"{s}_2_live.mp4"
    assert L1_TEXT in v.caption.toPlainText() and "第 1 / 2 个文件" in v.position.text()
    assert "3000×4000" in v.file_info.text(), "the size as shown (EXIF orientation 6: portrait)"
    # Z: 1:1 at the original's size, upright (the blue left quarter of the file is the top)
    c = v.canvas
    assert c.image is not None and c.image.width() < 3000
    _key(v, Qt.Key_Z)
    assert v.zoomed and c.zoom == 1.0 and (c.shown.width(), c.shown.height()) == (3000, 4000)
    assert pump(lambda: v.full_image is not None, 15) and v.full_jobs == 1
    full = v.full_image
    assert (full.width(), full.height()) == (3000, 4000)
    assert full.pixelColor(1500, 40).blue() > 150 and full.pixelColor(1500, 3950).red() > 150, "upright"
    vr = c.view_in_picture()
    assert abs(vr.width() - c.contentsRect().width() * c._dpr()) < 1.5, "1:1: a view's width of picture pixels"
    _key(v, Qt.Key_Z)
    assert not v.zoomed and v.full_image is None
    # ↓ the live photo: one page, its motion part plays in the window (muted, in a loop)
    _key(v, Qt.Key_Down)
    assert "第 2 / 2 个文件" in v.position.text() and v.canvas.live and v.canvas.hint == V.LIVE_HINT
    assert pump(lambda: v.player is not None and v.media_path.endswith(f"{s}_2_live.mp4")
                and v.player.frames >= 2, 20), (v.media_path, v.media_failed)
    p = v.player
    assert p.audio.isMuted() and p.player.loops() == -1 and v.controls.live.isVisible()
    assert v.media_stack.currentWidget() is p.video, "the live photo moves"
    # Z on the live photo: its still at 原尺寸 (the motion part waits), Z again: it moves again
    _key(v, Qt.Key_Z)
    assert v.zoomed and v.media_path == "" and v.media_stack.currentWidget() is v.canvas
    assert not v.controls.isVisible() and (c.shown.width(), c.shown.height()) == (320, 240)
    _key(v, Qt.Key_Z)
    assert not v.zoomed and pump(lambda: v.media_path.endswith(f"{s}_2_live.mp4") and p.frames >= 2, 20)
    # F11: fullscreen without the panel; Esc leaves fullscreen first, the next Esc closes
    _key(v, Qt.Key_F11, settle=False)
    assert pump(lambda: v.isFullScreen(), 5) and not v.panel.isVisible()
    _key(v, Qt.Key_Escape, settle=False)
    assert pump(lambda: not v.isFullScreen(), 5) and v.isVisible() and dlg.viewer is v and v.panel.isVisible()
    QTest.keyClick(v.canvas, Qt.Key_Escape)
    assert pump(lambda: dlg.viewer is None, 5) and v.running_threads == 0
    assert no_programs == [], "nothing went to the system player"


# ====================================================================== L2: quotes, 重复作品 and deletions
@pytest.fixture()
def fake_bin(og_tmp, monkeypatch):
    """The recycle bin: files are moved into ``og_tmp/bin`` (tests/test_trash.py); returns what was moved."""
    from cozone.core import trash

    bin_dir = og_tmp / "bin"
    bin_dir.mkdir()
    moved: list[str] = []

    def recycle(paths):
        for p in paths:
            os.replace(p, bin_dir / f"{len(moved)}_{os.path.basename(p)}")
            moved.append(p)
        return 0
    monkeypatch.setattr(trash, "_shell_recycle", recycle)
    monkeypatch.setattr(trash, "recycle_guard", lambda path, size=None, _cache=None: None)
    return moved


def folder_state(d: Path) -> dict:
    """Every file of ``d`` (also the hidden ones) -> (size, mtime, sha1): what "nothing written" compares."""
    out = {}
    for p in sorted(Path(d).iterdir()):
        if p.is_file():
            st = p.stat()
            out[p.name] = (st.st_size, st.st_mtime_ns, hashlib.sha1(p.read_bytes()).hexdigest())
    return out


class QuoteCase:
    """One platform's L2 world: author B's profile (subscribed, automatic name) and the quote links of author A."""
    platform = ""
    profile = ""                  # B's profile link (the subscription)
    b_dir = a_dir = ""            # folder names under <download folder>/<platform>
    quotes: list[str] = []        # the links pasted
    quoted: dict[str, list[str]] = {}    # B's quoted work id -> its media files (in B's folder)
    own: list[str] = []           # A's own media files (in A's folder)
    logged: list[str] = []        # log lines of the first paste (one per quote)
    b_files = 0                   # B's media files after the profile download


def x_case(site, link: str = "PhotoB") -> QuoteCase:
    """``link``: how the subscription's link spells @PhotoB (the folder is named so; the answers say "PhotoB")."""
    c = QuoteCase()
    c.platform, c.profile, c.b_dir, c.a_dir = "x", f"https://x.com/{link}", link, "QuoterA"
    tws = SITES.tweets(3)
    site.x_user("PhotoB", "摄影师B", tws)
    q = tws[1]                                         # the quoted one: B's middle tweet
    tid, ts = "1900000000000009999", tws[0]["ts"] + 10 * 86400
    site.data["x"]["results"] = {tid: LS.x_quote_answer(
        tid, ts, "QuoterA", "引用者A", "看看这张 https://t.co/quote1", q, "PhotoB", "摄影师B",
        own_media="https://pbs.twimg.com/media/OWNA00009999.jpg")}
    site.save()
    c.quotes = [f"https://x.com/QuoterA/status/{tid}"]
    c.quoted = {q["id"]: [f"{common.day_str(q['ts'])}_{q['id']}_1.jpg"]}
    c.own = [f"{common.day_str(ts)}_{tid}_1.jpg"]
    c.logged = [f"引用的推文：@PhotoB · {q['id']}，1 个媒体（存到 @PhotoB 的文件夹）"]
    c.b_files = 3
    return c


def threads_case(site, link: str = "artist") -> QuoteCase:
    """``link``: how the subscription's link spells @artist (the folder is named so; the posts say "artist")."""
    from cozone.engines import th_api
    from cozone.engines.base import ext_from_url

    def names(post) -> list[str]:
        day, code = common.day_str(post["taken_at"]), post["code"]
        return [f"{day}_{code}_{n}" + (".mp4" if m["kind"] == "video" else ext_from_url(m["url"], ".jpg"))
                for n, m in enumerate(th_api.media_of(post), 1)]

    c = QuoteCase()
    c.platform, c.profile, c.b_dir, c.a_dir = "threads", f"https://www.threads.com/@{link}", link, "nasa"
    th = LS.ThreadsWorld()
    t0 = 1793300000
    photo = th.post("DfE2eArtP1", "artist", t0, "原作：一张照片")
    video = th.post("DfE2eArtV2", "artist", t0 + 86400, "原作：一段视频", video=True)
    third = th.post("DfE2eArtP3", "artist", t0 + 2 * 86400, "没被引用的一张")
    th.profile("artist", [third, video, photo])
    q1 = th.post("DfE2eQteP1", "nasa", t0 + 5 * 86400, "引用一张照片")
    q2 = th.post("DfE2eQteV2", "nasa", t0 + 6 * 86400, "引用一段视频")
    c.quotes = [th.quote(q1, photo), th.quote(q2, video)]
    th.install(site)
    assert names(video)[0].endswith(".mp4") and names(photo)[0].endswith(".jpg")
    c.quoted = {photo["code"]: names(photo), video["code"]: names(video)}
    c.own = names(q1) + names(q2)
    c.logged = [f"引用的帖子：@artist · {p['code']}: 1 个媒体文件（存到 @artist 的文件夹）" for p in (photo, video)]
    c.b_files = 3
    return c


@pytest.mark.parametrize("platform,link", [("x", "PhotoB"), ("x", "photob"), ("threads", "artist"),
                                           ("threads", "Artist")])
def test_l2_a_pasted_quote_saves_the_quoted_work_once_and_a_deleted_one_stays_away(
        world, fake_bin, monkeypatch, platform, link):
    """G2 + G3 (+ subscriptions, scheduler, worker, library): author B's profile is subscribed (automatic name: B's
    folder is the one in use) and downloaded; then A's quote(s) of B's work(s) are pasted.  A's own media land in A's
    folder; the quoted media are B's very files (the profile's names): nothing is written in B's folder, the library
    has one copy of each work and 整理 → 重复作品 shows no group.  The quoted work(s) are deleted in the library
    window (the fake recycle bin; .og_deleted.txt in B's folder); the quote(s) pasted again: nothing of them comes
    back, 「被引用 / 转发的原作之前已删除…」 is logged once per task, .og_deleted.txt is byte for byte the same,
    已删除的作品 is unchanged and A's own media are still there.

    ``link``: the subscription's link spells the handle as the platform does, or in another case (x.com/photob,
    @Artist - links are pasted as found; the folder is named after the link, the quote answers name the author as
    the platform spells it: on Windows that is the same folder, and it must stay one folder for the library too)."""
    from cozone.core import trash
    from cozone.engines.base import DELETED_FILE, SECONDARY_DELETED_NOTE

    case = (x_case if platform == "x" else threads_case)(world.site, link)
    w = world.start()
    w.s.captions = True                                     # (the subscription saves 文案 too: nothing left to add)
    sub, created = w.subs.add(case.profile)
    assert created and sub.name == case.b_dir, "an automatic name"
    (t,) = world.update([sub])
    assert t.status == DONE and t.fail == 0, (t.message, log_text(t))
    out = world.out / platform
    b_dir, a_dir = out / case.b_dir, out / case.a_dir
    quoted_files = [n for names in case.quoted.values() for n in names]
    assert len([n for n in media(b_dir) if not n.endswith(".txt")]) == case.b_files
    assert set(quoted_files) <= set(media(b_dir)), media(b_dir)
    b_before = folder_state(b_dir)
    lib = w.library
    b_ids = sorted(lib.item_ids(platform, case.b_dir))
    assert len(b_ids) == case.b_files
    # A's quote(s), pasted
    tasks = paste(world, case.quotes)
    for t, line in zip(tasks, case.logged, strict=True):
        assert t.status == DONE and (t.ok, t.skip, t.fail) == (1, 1, 0), (t.message, log_text(t))
        assert line in log_text(t), log_text(t)
    assert set(case.own) <= set(media(a_dir)), media(a_dir)
    assert folder_state(b_dir) == b_before, "nothing new written in B's folder"
    assert sorted(lib.item_ids(platform, case.b_dir)) == b_ids, "the library has the very same B posts"
    assert lib.duplicate_groups() == [] and lib.duplicate_groups(names=True) == []
    dlg = w._open_library()
    assert dlg is not None and dlg.wait_idle(10)
    next(a for a in dlg.tools_menu.actions() if a.text() == "重复作品…").trigger()
    d = dlg._dups
    assert d is not None and d.isVisible() and d.groups == [] and d.tree.topLevelItemCount() == 0
    assert d.summary.text().startswith("没有发现重复作品"), d.summary.text()
    d.close()
    # the quoted work(s) deleted in the library window (to the fake bin)
    rows = [r for r in dlg.rows if r["work_id"] in case.quoted and r["folder"] == str(b_dir)]
    assert len(rows) == len(case.quoted), [(r["work_id"], r["folder"]) for r in dlg.rows]
    monkeypatch.setattr(dlg, "_confirm", lambda title, text: True)
    assert dlg.delete_selected(rows) and dlg.wait_op(20) and dlg.wait_idle(10)
    kind, res, err = dlg.last_op
    assert kind == "delete" and err is None and res["posts"] == len(case.quoted), res
    assert sorted(os.path.basename(p) for p in fake_bin if not p.endswith(".txt")) == sorted(quoted_files)
    ledger = (b_dir / DELETED_FILE).read_bytes()
    deleted = trash.deleted_records([str(b_dir)])
    assert len(deleted) == len(case.quoted)
    dd = dlg.open_deleted()
    shown = [list(r.values()) for r in dd.records]
    assert len(dd.records) == len(case.quoted) and dd.model.rowCount() == len(case.quoted)
    b_after_delete = folder_state(b_dir)
    own_before = folder_state(a_dir)
    # the quote(s) pasted again: the quoted work stays away
    tasks = paste(world, case.quotes)
    for t in tasks:
        assert t.status == DONE and (t.ok, t.skip, t.fail) == (0, 1, 0), (t.message, log_text(t))
        assert log_text(t).count(SECONDARY_DELETED_NOTE) == 1, log_text(t)
        assert "没有可下载" not in log_text(t)
    assert (b_dir / DELETED_FILE).read_bytes() == ledger, ".og_deleted.txt byte for byte"
    assert folder_state(b_dir) == b_after_delete and not set(quoted_files) & set(media(b_dir))
    assert folder_state(a_dir) == own_before and set(case.own) <= set(media(a_dir)), "A's own media stay"
    assert trash.deleted_records([str(b_dir)]) == deleted
    dd = dlg.open_deleted()
    assert [list(r.values()) for r in dd.records] == shown, "已删除的作品 is unchanged"
    assert not [i for i in lib.item_ids(platform, case.b_dir) if lib.row(i)["work_id"] in case.quoted]
    dd.close()
    # B's next update skips it too (the record is the folder's: the profile honours it as ever)
    (t,) = world.update([sub])
    assert t.status == DONE and t.ok == 0 and t.fail == 0, (t.message, log_text(t))
    assert (b_dir / DELETED_FILE).read_bytes() == ledger and not set(quoted_files) & set(media(b_dir))


@pytest.mark.parametrize("platform", ["x", "threads"])
def test_l2_duplicates_keep_the_copy_in_the_folder_an_x_or_threads_subscription_uses(
        world, fake_bin, monkeypatch, platform):
    """Plan G3 [2]: 「在用」 is also 「订阅正在用的文件夹」 - B's folder here, the one the auto-named X / Threads
    subscription downloads into (X / Threads folders are found by the handle: no .og_account).  A copy of one of B's
    works sits in another folder and is the newer download.  整理 → 重复作品 keeps B's copy (「（在用）」: it has every
    file) and offers the other one for the bin; v0.11's rule (same files: the newer download) would keep the copy and
    trash the one the subscription uses - recorded as deleted there, so its updates skip the work for good.  After
    「移到回收站」 the next update of B downloads nothing."""
    import shutil

    from cozone.engines.base import DELETED_FILE
    from cozone.gui import library_dialog as LD

    case = (x_case if platform == "x" else threads_case)(world.site)
    w = world.start()
    w.s.captions = True
    sub, _ = w.subs.add(case.profile)
    (t,) = world.update([sub])
    assert t.status == DONE and t.fail == 0, (t.message, log_text(t))
    b_dir = world.out / platform / case.b_dir
    copy_dir = world.out / platform / f"{case.b_dir}_备份"
    wid, names = next(iter(case.quoted.items()))
    copy_dir.mkdir()
    for n in names:
        shutil.copy2(b_dir / n, copy_dir / n)
    time.sleep(0.05)
    w.library.scan(world.out)                               # (重建索引: the copy is the newer download)
    groups = w.library.duplicate_groups(names=True)
    assert [sorted(c["folder"] for c in g) for g in groups] == [sorted([str(b_dir), str(copy_dir)])]
    dlg = w._open_library()
    assert dlg is not None and dlg.wait_idle(10)
    d = dlg.open_duplicates()
    assert d is not None and len(d.groups) == 1 and d.groups[0][0]["work_id"] == wid
    kept = d.groups[0][d.keep[0]]["folder"]
    top = d.tree.topLevelItem(0)
    texts = sorted(top.child(k).text(0) for k in range(top.childCount()))
    assert kept == str(b_dir) and d.checked == [True] and d.missing == [0], (kept, texts)
    assert texts == sorted([LD.IN_USE_MARK + str(b_dir), str(copy_dir)]), texts
    assert dlg.delete_duplicates(d.extra_ids(), confirm=False) and dlg.wait_op(20) and dlg.wait_idle(10)
    assert sorted(os.path.dirname(p) for p in fake_bin) == [str(copy_dir)] * len(names)
    assert (copy_dir / DELETED_FILE).is_file() and not (b_dir / DELETED_FILE).exists()
    (t,) = world.update([sub])
    assert t.status == DONE and t.ok == 0 and set(names) <= set(media(b_dir)), (t.message, log_text(t))


# ====================================================================== L3: 收藏不怕丢 with v0.13 content
def user_state(lib, root: Path) -> dict:
    """(folder relative to ``root``, work id) -> (★, 标签, 新, 来自订阅, 下载时间 or None) of every post; the 下载时间
    only for posts with ★ / 标签 / 新 (the only ones a snapshot keeps it for)."""
    data = {int(d["id"]): d for d in lib.user_data()}
    out = {}
    for i in lib.item_ids():
        r = lib.row(i)
        d = data.get(int(i)) or {}
        key = (os.path.relpath(r["folder"], root), r["work_id"])
        assert key not in out, key
        out[key] = (bool(r["favorite"]), tuple(sorted(lib.tags_of(i))), bool(r["is_new"]), str(d.get("new_src") or ""),
                    round(float(d["added_at"]), 1) if d else None)
    return out


class L3:
    """What :func:`l3_world` downloaded and marked: ``before`` = :func:`user_state` with the ★ / 标签."""
    w = None
    before: dict = {}
    copy_key: tuple = ()


def l3_world(world) -> L3:
    """A B站 subscription brings a video and three 图文 (G1: stems <YYYYMMDD>_<id>_<n>, the newest with a live photo),
    a pasted X quote tweet (G2) brings @PhotoB's quoted tweet into @PhotoB's folder, and a copy of one 图文 sits in
    another folder (a backup the user made).  ★ / 标签 on two 图文, on the live-photo post and on the quoted post."""
    import shutil

    site = world.site
    site.bili_up(MID, UP, SITES.videos("e2e-l3", 1))
    posts = SITES.opus_posts("e2e-l3", 3, pics=2)
    live_post, star_post, tag_post = posts                  # (newest first)
    live_post["pics"][1]["live"] = f"https://upos-sz-mirrorcos.bilivideo.com/live/{live_post['id']}_1.mp4"
    site.bili_opus(MID, posts)
    q = SITES.tweets(2)[0]
    tid = "1900000000000008888"
    site.data["x"]["results"] = {tid: LS.x_quote_answer(tid, q["ts"] + 3 * 86400, "QuoterA", "引用者A", "引用一张",
                                                        q, "PhotoB", "摄影师B")}
    site.save()
    w = world.start()
    w.s.captions = True
    sub, _ = w.subs.add(f"https://space.bilibili.com/{MID}")
    (t,) = world.update([sub])
    assert t.status == DONE and not t.incomplete and t.fail == 0, (t.message, log_text(t))
    (tq,) = paste(world, [f"https://x.com/QuoterA/status/{tid}"])
    assert tq.status == DONE and tq.ok == 1, (tq.message, log_text(tq))
    up = world.out / "bilibili" / UP
    sl = stem(live_post)
    assert {f"{sl}_1.jpg", f"{sl}_2.jpg", f"{sl}_2_live.mp4"} <= set(media(up))
    day = common.day_str(q["ts"])
    assert media(world.out / "x" / "PhotoB") == [f"{day}_{q['id']}.txt", f"{day}_{q['id']}_1.jpg"]
    copy_dir = world.out / "bilibili" / f"{UP}_备份"
    copy_dir.mkdir()
    for n in media(up):
        if n.startswith(stem(star_post)):
            shutil.copy2(up / n, copy_dir / n)
    lib = w.library
    lib.scan(world.out)
    ids = {(Path(lib.row(i)["folder"]).name, lib.row(i)["work_id"]): i for i in lib.item_ids()}
    lib.set_favorite([ids[(UP, star_post["id"])], ids[(UP, live_post["id"])], ids[("PhotoB", q["id"])]], True)
    lib.add_tags([ids[(UP, tag_post["id"])]], "风景")
    lib.add_tags([ids[(UP, live_post["id"])]], "实况")
    lib.add_tags([ids[("PhotoB", q["id"])]], "引用")
    r = L3()
    r.w, r.before = w, user_state(lib, world.out)
    r.copy_key = (os.path.join("bilibili", f"{UP}_备份"), star_post["id"])
    assert r.before[r.copy_key][:3] == (False, (), False)
    assert r.before[(os.path.join("bilibili", UP), star_post["id"])][0]
    assert [sum(1 for v in r.before.values() if v[k]) for k in range(3)] == [3, 3, 4], "★ 3, 标签 3, 新 4"
    return r


def test_l3_stars_and_tags_on_v013_content_come_back_after_a_damaged_index(world, fresh_appdata):
    """G3's 收藏不怕丢 on what G1 / G2 download (:func:`l3_world`): the main window's daily tick (a fake clock:
    yesterday) takes the snapshot; library.db is then damaged (garbage) and the program started again: 一键恢复
    renames the bad file (kept byte for byte), rebuilds the index and brings ★ / 标签 / 新 / 下载时间 back on exactly
    those posts - the copy of a starred 图文 in the other folder gets nothing.

    The cycle collector is off from the start to the end of the restore: whether 一键恢复 works must not depend on when
    Python happens to free an sqlite3 connection the program never closed (an open handle keeps library.db from being
    renamed on Windows)."""
    import gc

    from cozone.core import userdata as U
    from cozone.gui import library_dialog as LD

    U._reset_for_tests()
    r = l3_world(world)
    yesterday = time.time() - 86400
    r.w._daily_tick(yesterday)
    snaps = U.snapshots()
    assert [d for d, _ in snaps] == [time.strftime("%Y%m%d", time.localtime(yesterday))], snaps
    kept = U.counts(U.load(snaps[0][1]))
    assert (kept["posts"], kept["favorites"], kept["tagged"], kept["new"]) == (5, 3, 3, 4), kept
    world.stop()
    gc.collect()                                            # (the first window's process is over: nothing of it open)
    db = fresh_appdata / "library.db"
    db.write_bytes(b"\x00 garbage, not a database " * 400)
    raw = db.read_bytes()
    gc.disable()
    try:
        w = world.start()
        assert w.library is None and w._lib_problem
        assert pump(lambda: w.notices.count_of(LD.RESTORE_KEY) == 1, 5), w.notices.texts()
        assert w._open_library() is None and w._restore_dlg is not None and w._restore_dlg.isVisible()
        d = w._restore_dlg
        assert d.start() and d.wait(120) and d.result is not None, d.status.text()
    finally:
        gc.enable()
    day = time.strftime("%Y-%m-%d", time.localtime(yesterday))
    assert f"从 {day} 的快照接回了 5 个作品的收藏 / 标签 / 新" in d.status.text(), d.status.text()
    moved = [p for p in fresh_appdata.iterdir() if p.name.startswith(U.DAMAGED_PREFIX) and p.suffix == ".db"]
    assert len(moved) == 1 and moved[0].read_bytes() == raw, "the damaged file is kept, renamed"
    assert w.library is not None and w.library.quick_check() == "ok"
    assert user_state(w.library, world.out) == r.before, "★ / 标签 / 新 / 下载时间 on exactly those posts"
    dlg = w._open_library()
    assert dlg is not None and dlg.wait_idle(10)
    assert {(Path(x["folder"]).name, x["work_id"]) for x in dlg.rows if x["favorite"]} == \
        {(Path(k[0]).name, k[1]) for k, v in r.before.items() if v[0]}


def test_l3_export_and_import_take_stars_and_tags_to_another_download_folder(world, og_tmp, monkeypatch):
    """整理 → 「导出收藏与标签…」 in the main window's 已下载内容 (:func:`l3_world`'s posts), then 「导入…」 in the
    library of another download folder - the same files under another root, as on another PC: ★ / 标签 / 新 /
    下载时间 land on the same posts (the same relative folders), the copy in the other folder gets nothing there
    either."""
    import shutil

    from cozone.core.library import Library
    from cozone.gui import library_dialog as LD
    from cozone.gui.library_dialog import LibraryDialog

    r = l3_world(world)
    dlg = r.w._open_library()
    assert dlg is not None and dlg.wait_idle(10)
    out = og_tmp / "收藏与标签.json"
    monkeypatch.setattr(dlg, "_ask_userdata_path", lambda save: str(out))
    next(a for a in dlg.tools_menu.actions() if a.text() == LD.UD_EXPORT).trigger()
    assert out.is_file() and dlg.hint.text().startswith("已导出 5 个作品的收藏 / 标签 / 新（★ 3，有标签 3，新 4）"), \
        dlg.hint.text()
    root2 = og_tmp / "另一台电脑" / "下载"
    shutil.copytree(world.out, root2)
    lib2 = Library(og_tmp / "另一台电脑" / "library.db")
    lib2.scan(root2)
    assert {k: v[:3] for k, v in user_state(lib2, root2).items()} == {k: (False, (), False) for k in r.before}
    dlg2 = LibraryDialog(lib2, lambda: str(root2))
    dlg2.show()
    try:
        assert dlg2.wait_idle(10)
        monkeypatch.setattr(dlg2, "_ask_userdata_path", lambda save: str(out))
        monkeypatch.setattr(dlg2, "_confirm", lambda title, text: True)
        next(a for a in dlg2.tools_menu.actions() if a.text() == LD.UD_IMPORT).trigger()
        assert dlg2.wait_op(30) and dlg2.wait_idle(10)
        assert dlg2.hint.text() == "从「收藏与标签.json」接回了 5 个作品的收藏 / 标签 / 新", dlg2.hint.text()
        assert user_state(lib2, root2) == r.before, "the same posts under the other root"
    finally:
        dlg2.close()
        lib2.close()


"""v0.14 G3: BT and YouTube task rows, their menus, the file list, 「BT 未完成的数据」, filters and subscriptions.

* rows from scripted transfer events (metadata -> checking -> downloading -> stalled -> moving -> finished, through
  the scheduler's own ``_track_transfer``): the 信息 texts, 「1.2GB/5.9GB」, the byte bar (busy while the size is
  unknown), the colour, the 目标 tooltip; 「暂停中…（保存续传点）」 while a stop is under way; the snapshot after a
  restart; a big YouTube / B站 file shows its time left; narrow columns drop the 信息 parts from the end;
* the status bar 「运行 1 · 排队 0 · ↓117MB/s ↑1.0MB/s」 and the tray tooltip (Windows' limit);
* the context menu per status (复制磁力链接 / 选择文件… / 删除任务（保留文件） / 删除任务和已下载的数据), never a login
  entry for YouTube / BT; 「删除任务和已下载的数据」 waits for the worker, expands folders into files, lists what the
  Recycle Bin refused (core/trash with fakes); 「选择文件…」 restarts through ``Scheduler.restart``; the metadata
  notice; the finished balloon;
* the file list: tri-state tree, filter, 全选 / 全不选 / 只要视频 / 反选, pad files hidden, duplicate and long names,
  50 000 files, the footer with a fake free space, progress from a resume file;
* 维护 → 清理 → 「BT 未完成的数据」; the platform filter and the archive; YouTube subscriptions, magnets refused.

Offscreen, in-process Qt; no network, no worker process (fake procs where a worker is needed), no real Recycle Bin.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontMetrics, QGuiApplication
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core import torrent_meta as TM
from cozone.core import trash
from cozone.core.bt_policy import BT_REMOVED_MESSAGE
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.scheduler import DONE, PAUSED, QUEUED, RUNNING, STOP_NOTES, TaskState
from cozone.gui import bt_files_dialog as BF
from cozone.gui import maintenance_dialog as MD
from cozone.gui import mw_input
from cozone.gui import mw_tasks as mwt
from cozone.gui import mw_tray
from cozone.gui import task_model as TMOD
from cozone.gui.app import ui_color
from cozone.gui.main_window import MainWindow
from tests import qt_helpers
from tests.test_gui_v014_input import (GB, H, H2, MAGNET, close_window, make_settings, multi_torrent, torrent_bytes,
                                       write_torrent)
from tests.test_gui_v014_input import no_real_dialogs  # noqa: F401 (autouse here too: a modal window fails, never blocks)

MIB = 1024 * 1024
qt_helpers.silence_message_boxes(mwt)


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: the BT retirement assertions of this file pin the gate-closed behaviour; the default gate is open."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def win(app, fresh_appdata, og_tmp):
    w = MainWindow(make_settings(og_tmp))
    w._set_paused(True)
    yield w
    close_window(w)
    w.deleteLater()
    qt_helpers.flush_deferred_deletes()


class _Menu(mwt.QMenu):
    last = None

    def exec(self, *a, **k):
        _Menu.last = self
        return None


def _entries(w, monkeypatch, st) -> dict:
    monkeypatch.setattr(mwt, "QMenu", _Menu)
    w.bridge.changed.emit(st)
    QApplication.processEvents()
    w._reselect([st.id])
    w._context_menu(w.table.viewport().rect().center())
    return {a.text().split("\t")[0]: a for a in _Menu.last.actions() if not a.isSeparator()}


def _bt_task(w, url=MAGNET, bt=None, status=QUEUED) -> TaskState:
    # v0.26.2: built-in BT download is gone - Scheduler.add refuses a BT spec, so a historical record enters
    # through restore (the only door left).  The requested status is then forced for the display tests, exactly
    # as the old add() helper did; the scheduler itself never runs a BT task again.
    spec = TaskSpec(url=url, platform="bt", kind="single", out_dir=w.s.bt_root(),
                    options=TaskOptions(bt=dict(bt or {})))
    st = w.sched.restore(TaskState(spec, status=status))
    st.status = status
    w.bridge.changed.emit(st)
    QApplication.processEvents()
    return st


def _transfer(w, st, **ev) -> None:
    base = {"name": "ubuntu-24.04.iso", "folder": "", "state": "downloading", "done": 0, "total": 0, "got": 0,
            "down": 0, "up": 0, "uploaded": 0, "peers": 0, "seeds": 0, "eta": None, "files": 1, "hint": ""}
    base.update(ev)
    w.sched._track_transfer(st, base)
    w.bridge.changed.emit(st)
    QApplication.processEvents()


def _cell(w, st, col, role=Qt.DisplayRole):
    row = w.model._index[st.id]
    return w.model.data(w.model.index(row, col), role)


# ====================================================================== rows
def test_bt_rows_from_scripted_transfer_events(win):
    w = win
    st = _bt_task(w, status=RUNNING)
    assert _cell(w, st, 0) == "BT / 磁力" and _cell(w, st, 1) == "磁力"
    assert _cell(w, st, 0, Qt.ForegroundRole) == ui_color("bt")
    _transfer(w, st, state="metadata", peers=5)
    assert _cell(w, st, TMOD.COL_INFO) == "正在获取种子信息…（已连接 5 个节点）"
    assert _cell(w, st, TMOD.COL_FILES) == "" and _cell(w, st, TMOD.COL_PROGRESS) == 0.0
    assert st.xfer_total == 0 and st.total == 0                     # the busy bar: no size known yet
    _transfer(w, st, state="checking", done=37, total=100)
    assert _cell(w, st, TMOD.COL_INFO) == "校验 37%"
    done, total = int(1.2 * GB), int(5.9 * GB)
    _transfer(w, st, state="downloading", done=done, total=total, got=done, down=112 * MIB, up=MIB, eta=52,
              peers=63, seeds=41, uploaded=180 * MIB, folder=r"D:\dl\bt\.incomplete\c12fe1c06bba254a")
    assert _cell(w, st, TMOD.COL_INFO) == "↓112MB/s ↑1.0MB/s · 剩余 52 秒 · 节点 63（做种 41）"
    assert _cell(w, st, TMOD.COL_FILES) == "1.2GB/5.9GB"
    assert abs(_cell(w, st, TMOD.COL_PROGRESS) - done / total) < 1e-6
    assert _cell(w, st, TMOD.COL_TARGET) == "ubuntu-24.04.iso"
    tip = _cell(w, st, TMOD.COL_TARGET, Qt.ToolTipRole)
    assert f"哈希：{H}" in tip and r"文件夹：D:\dl\bt\.incomplete\c12fe1c06bba254a" in tip and "已上传：180 MB" in tip
    _transfer(w, st, state="downloading", done=done, total=total, got=done, down=40 * MIB, up=MIB, eta=None,
              peers=12, seeds=3, hint="磁盘跟不上")
    assert _cell(w, st, TMOD.COL_INFO) == "↓40.0MB/s ↑1.0MB/s · 磁盘跟不上 · 节点 12（做种 3）"
    assert "瓶颈：磁盘跟不上" in _cell(w, st, TMOD.COL_TARGET, Qt.ToolTipRole)
    _transfer(w, st, state="stalled", done=done, total=total, seeds=0)
    assert _cell(w, st, TMOD.COL_INFO) == "没有可用的节点，继续等待…"
    # (v0.14 review ux_docs-5: stalled with peers connected - none of them has the missing data)
    _transfer(w, st, state="stalled", done=done, total=total, peers=12, seeds=3)
    assert _cell(w, st, TMOD.COL_INFO) == "连上 12 个节点，但缺的数据没有人有，继续等待…"
    _transfer(w, st, state="moving", done=total, total=total)
    assert _cell(w, st, TMOD.COL_INFO) == "正在移到保存位置…"
    _transfer(w, st, state="finished", done=total, total=total)
    assert _cell(w, st, TMOD.COL_INFO) == "下载完成，正在收尾…" and _cell(w, st, TMOD.COL_PROGRESS) == 1.0
    # a stop under way: the scheduler's note
    st.stopping, st.message = "pause", STOP_NOTES["pause"]
    assert _cell(w, st, TMOD.COL_INFO) == "暂停中…（保存续传点）"
    # (a 种子 task reads 种子)
    t2 = _bt_task(w, url=f"magnet:?xt=urn:btih:{H2}", bt={"torrent": "x.torrent"})
    assert _cell(w, t2, 1) == "种子"


def test_the_busy_bar_and_the_name_of_a_torrent(win):
    """A torrent's bar is busy only while its size is unknown (it has no file events before its end, so its file count
    says nothing); the 目标 name follows the transfer events even when the folder stays the same."""
    w = win
    st = _bt_task(w, url=f"magnet:?xt=urn:btih:{H}", status=RUNNING)
    assert _cell(w, st, TMOD.COL_TARGET) == f"{H[:8]}…" and TMOD.progress_busy(st)
    _transfer(w, st, state="metadata", peers=3, name="")
    assert TMOD.progress_busy(st) and _cell(w, st, TMOD.COL_TARGET) == f"{H[:8]}…"
    _transfer(w, st, state="downloading", done=GB, total=4 * GB, got=GB, name="debian-13.iso")
    assert st.total == 0 and not TMOD.progress_busy(st), "bytes known: the bar shows them"
    assert _cell(w, st, TMOD.COL_TARGET) == "debian-13.iso"
    st.status, st.xfer_total = PAUSED, 0
    assert not TMOD.progress_busy(st), "only a running task is busy"
    web = w.sched.add(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=w.s.out_dir))
    assert not TMOD.progress_busy(web)
    web.status = RUNNING
    assert TMOD.progress_busy(web)
    web.total = 3
    assert not TMOD.progress_busy(web), "the old platforms: as before"


def test_a_disguised_torrent_name_is_shown_neutralised(win):
    """A right-to-left override (U+202E) in a torrent's name would show 「movie<RLO>4pm.exe」 as 「movieexe.mp4」:
    the row and its tooltip show it as �, as the file list does (the files on disk are named by safe_layout)."""
    w = win
    st = _bt_task(w, url=f"magnet:?xt=urn:btih:{H}&dn=movie%E2%80%AE4pm.exe", status=RUNNING)
    assert _cell(w, st, TMOD.COL_TARGET) == "movie�4pm.exe"
    _transfer(w, st, state="downloading", done=1, total=10, name="show\u202egpj.scr")
    assert _cell(w, st, TMOD.COL_TARGET) == "show�gpj.scr"
    assert "\u202e" not in _cell(w, st, TMOD.COL_TARGET, Qt.ToolTipRole) and "\u202e" not in TMOD.bt_name(st)


def test_old_platform_rows_keep_their_info_tooltip(win):
    w = win
    x = w.sched.add(TaskSpec(url="https://x.com/nasa/status/1", platform="x", kind="single", out_dir=w.s.out_dir))
    yt = w.sched.add(TaskSpec(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", platform="youtube", kind="single",
                              out_dir=w.s.out_dir))
    for st in (x, yt):
        st.status, st.total, st.message = RUNNING, 1, "第 1 页"
        st.cur_name, st.cur_done, st.cur_total = "20251030_123_1.mp4", MIB, 30 * MIB
        st.speed, st.last_bytes_at = MIB, time.monotonic()
        w.bridge.changed.emit(st)
    QApplication.processEvents()
    assert _cell(w, x, TMOD.COL_INFO, Qt.ToolTipRole) == "第 1 页", "v0.13's tooltip"
    assert _cell(w, yt, TMOD.COL_INFO, Qt.ToolTipRole) == _cell(w, yt, TMOD.COL_INFO), "the whole text it may drop"


def test_the_search_box_finds_torrents_by_their_kind(win):
    w = win
    st = _bt_task(w, url=f"magnet:?xt=urn:btih:{H2}&dn=x", bt={"torrent": "x.torrent"})
    other = _bt_task(w)
    w.proxy.set_text("种子")
    assert [w.proxy.task_at(r).id for r in range(w.proxy.rowCount())] == [st.id]
    w.proxy.set_text("磁力")
    assert {w.proxy.task_at(r).id for r in range(w.proxy.rowCount())} == {st.id, other.id}, "(BT / 磁力)"
    w.proxy.set_text("")


def test_a_paused_torrent_keeps_size_and_share_after_a_restart(win):
    w = win
    st = _bt_task(w, status=RUNNING)
    _transfer(w, st, state="downloading", done=int(1.2 * GB), total=int(5.9 * GB), got=int(1.2 * GB))
    st.status = PAUSED
    st.message = S.PAUSED_NOTE
    w.sched._end_transfer(st)
    again = TaskState.from_dict(st.to_dict())
    assert again.xfer["total"] == int(5.9 * GB) and again.status == PAUSED
    w.sched.remove(st.id)
    w.model.remove_ids({st.id})
    again = w.sched.restore(again)
    QApplication.processEvents()
    # v0.26.2: restore retires an unfinished BT record to FAILED (it can never resume); its size / share stay
    assert again.status == S.FAILED and again.message == BT_REMOVED_MESSAGE
    assert _cell(w, again, TMOD.COL_FILES) == "1.2GB/5.9GB"
    assert abs(_cell(w, again, TMOD.COL_PROGRESS) - 1.2 / 5.9) < 0.01
    sig = mwt._save_signature(again)
    assert sig[-1] == tuple(sorted(again.xfer.items())), "the snapshot is in the save signature"
    again.xfer_down = 5.0                                   # (live rates are not)
    assert mwt._save_signature(again) == sig


def test_a_big_youtube_or_bilibili_file_shows_its_time_left(win):
    w = win
    rows = {}
    for url, platform, size in (("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube", 200 * MIB),
                                ("https://www.bilibili.com/video/BV1GJ411x7h7", "bilibili", 200 * MIB),
                                ("https://x.com/nasa/status/1", "x", 200 * MIB),
                                ("https://www.youtube.com/watch?v=aBcD_eFg-12", "youtube", 5 * MIB)):
        st = w.sched.add(TaskSpec(url=url, platform=platform, kind="single", out_dir=w.s.out_dir))
        st.status, st.total = RUNNING, 1
        st.cur_name, st.cur_done, st.cur_total = "20251101_x_标题.mp4", 50 * MIB if size > 10 * MIB else MIB, size
        st.speed, st.last_bytes_at = 10 * MIB, time.monotonic()
        rows[(platform, size)] = st
        w.bridge.changed.emit(st)
    QApplication.processEvents()
    yt = rows[("youtube", 200 * MIB)]
    assert _cell(w, yt, TMOD.COL_INFO) == "20251101_x_标题.mp4  50.0MB/200.0MB · 10.0MB/s · 剩余 15 秒"
    assert _cell(w, rows[("bilibili", 200 * MIB)], TMOD.COL_INFO).endswith("· 剩余 15 秒")
    assert "剩余" not in _cell(w, rows[("x", 200 * MIB)], TMOD.COL_INFO), "the old platforms: as before"
    assert "剩余" not in _cell(w, rows[("youtube", 5 * MIB)], TMOD.COL_INFO)
    assert 0.24 < _cell(w, yt, TMOD.COL_PROGRESS) < 0.26, "the bar counts the file's bytes"


def test_info_parts_go_from_the_end_in_a_narrow_column(app):
    fm = QFontMetrics(QApplication.font())
    text = "↓112MB/s ↑1.0MB/s · 剩余 52 秒 · 节点 63（做种 41）"
    full = fm.horizontalAdvance(text)
    assert TMOD.fit_parts(text, fm, full) == text
    two = "↓112MB/s ↑1.0MB/s · 剩余 52 秒 …"
    assert TMOD.fit_parts(text, fm, fm.horizontalAdvance(two)) == two
    one = "↓112MB/s ↑1.0MB/s …"
    assert TMOD.fit_parts(text, fm, fm.horizontalAdvance(one)) == one
    tiny = TMOD.fit_parts(text, fm, 30)
    assert tiny.endswith("…") and fm.horizontalAdvance(tiny) <= 30
    assert TMOD.eta_text(260) == "4 分 20 秒" and TMOD.eta_text(3900) == "1 小时 5 分" and TMOD.eta_text(0) == "0 秒"
    assert TMOD.rate_text(0) == "0B/s" and TMOD.rate_text(117 * MIB) == "117MB/s"
    assert TMOD.rate_text(512 * 1024) == "512KB/s" and TMOD.rate_text(MIB) == "1.0MB/s"


def test_only_bt_and_youtube_rows_drop_their_info_parts(win):
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QStyleOptionViewItem

    w = win
    st = _bt_task(w, status=RUNNING)
    _transfer(w, st, state="downloading", done=1, total=10, down=112 * MIB, up=MIB, eta=52, peers=63, seeds=41)
    x = w.sched.add(TaskSpec(url="https://x.com/nasa/status/1", platform="x", kind="single", out_dir=w.s.out_dir))
    x.status, x.cur_name, x.cur_done, x.cur_total = RUNNING, "20251030_123_1.jpg", MIB, 4 * MIB
    x.speed, x.last_bytes_at = MIB, time.monotonic()
    w.bridge.changed.emit(x)
    QApplication.processEvents()
    d = w.table.itemDelegateForColumn(TMOD.COL_INFO)
    assert isinstance(d, TMOD.InfoDelegate)
    assert isinstance(w.table.itemDelegateForColumn(TMOD.COL_TARGET), TMOD.TargetDelegate)
    fm = w.table.fontMetrics()
    want = {"bt": "↓112MB/s ↑1.0MB/s · 剩余 52 秒 …", "x": "20251030_123_1.jpg  1.0MB/4.0MB …"}
    texts = {}
    for t in (st, x):
        idx = w.proxy.mapFromSource(w.model.index(w.model._index[t.id], TMOD.COL_INFO))
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, fm.horizontalAdvance(want[t.spec.platform]) + 12, 30)
        opt.fontMetrics = fm
        d.initStyleOption(opt, idx)
        texts[t.spec.platform] = opt.text
    assert texts["bt"] == want["bt"]
    assert texts["x"] == "20251030_123_1.jpg  1.0MB/4.0MB · 1.0MB/s", "an old platform's row: Qt's own … as before"


def test_status_bar_and_tray_tooltip_carry_the_speeds(win):
    w = win
    web = w.sched.add(TaskSpec(url="https://x.com/nasa/status/1", platform="x", kind="single", out_dir=w.s.out_dir))
    web.status, web.speed, web.last_bytes_at = RUNNING, 2.4 * MIB, time.monotonic()
    w._update_status()
    assert w.status_label.text() == "运行 1 · 排队 0 · 2.4MB/s", "no torrent: as before"
    # v0.26.2: a historical BT record is excluded from the counts and adds no rate - restore retires it to FAILED
    # and it can never run again, so the bar keeps the single web speed (no ↓/↑ torrent arrows, no upload rate)
    st = _bt_task(w, status=RUNNING)
    _transfer(w, st, state="downloading", done=1, total=10, down=117 * MIB - 2.4 * MIB, up=MIB, peers=3)
    st.status = S.FAILED
    w._update_status()
    assert w.status_label.text() == "运行 1 · 排队 0 · 2.4MB/s"
    assert "↓" not in w.status_label.text() and "↑" not in w.status_label.text()
    tip = w.tray.toolTip()
    assert tip.startswith("COZONE v") and "运行 1 · 排队 0 · 2.4MB/s" in tip and len(tip) <= 127
    assert len(mwt.tray_tip("x" * 300)) == mwt.TRAY_TIP_MAX == 127
    st.status = web.status = QUEUED
    w._update_status()
    assert w.tray.toolTip() == f"COZONE v{mwt.__version__}\n运行 0 · 排队 1", "the BT record is not queued either"


# ====================================================================== the context menu
def test_bt_and_youtube_menus(win, monkeypatch):
    w = win
    st = _bt_task(w)
    # v0.26.2: a BT record's menu is read-only in every state - view results / open folder / copy magnet / copy log
    e = _entries(w, monkeypatch, st)
    assert "复制磁力链接" in e and "打开文件夹" in e and "复制日志（已脱敏）" in e
    assert "旧版 BT 记录（只读）" in e and not e["旧版 BT 记录（只读）"].isEnabled()
    assert "查看下载结果…" in e and e["查看下载结果…"].isEnabled()
    assert "在浏览器打开链接" not in e and "复制链接" not in e and "选择文件…" not in e
    assert not [k for k in e if "已下载内容" in k], "BT downloads are not in the library"
    for gone in (mwt.REMOVE_TEXT, "删除任务和已下载的数据（移到回收站）", "⏸ 暂停", "▶ 继续", "暂停本平台（BT / 磁力）"):
        assert gone not in e
    for status, kind in ((S.NEED_LOGIN, "need_login"), (S.NEED_VERIFY, "need_verify"), (DONE, "need_login"),
                         (PAUSED, "")):
        st.status, st.error_kind = status, kind
        e = _entries(w, monkeypatch, st)
        assert not [k for k in e if "登录" in k or "处理验证" in k]
        assert "⏸ 暂停" not in e and "▶ 继续" not in e and "选择文件…" not in e and mwt.REMOVE_TEXT not in e
        assert "复制磁力链接" in e and "旧版 BT 记录（只读）" in e
    yt = w.sched.add(TaskSpec(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", platform="youtube", kind="single",
                              out_dir=w.s.out_dir))
    yt.status, yt.error_kind = S.NEED_LOGIN, "need_login"
    e = _entries(w, monkeypatch, yt)
    assert "在浏览器打开链接" in e and "复制链接" in e and "复制磁力链接" not in e and "从列表移除（文件保留）" in e
    assert not [k for k in e if "登录" in k or "处理验证" in k]


def test_copy_magnet_and_open_folder(win, og_tmp, monkeypatch):
    w = win
    st = _bt_task(w)
    assert w._copy_magnets([st]) == MAGNET == QGuiApplication.clipboard().text()
    src = og_tmp / "src"
    src.mkdir()
    p = write_torrent(src, torrent_bytes("a.iso", length=5, trackers=("udp://t1:1", "udp://t2:2")))
    # v0.26.2: the retired import hook refuses a .torrent - no task, no stored copy, the input box untouched
    before = w.input.toPlainText()
    added, dup, errors = w._import_torrents([p])
    assert (added, dup) == (0, 0) and errors == [f"{p.name}：{mw_input.BT_REMOVED_HINT}"]
    assert w.input.toPlainText() == before
    info = TM.read_torrent(p)                        # pure parsing stays available for resource search
    full = TM.magnet_uri(info)                       # the link a search hands out: with the .torrent's trackers
    t2 = _bt_task(w, url=full, bt={"torrent": str(p)})
    assert w._copy_magnets([t2]) == full
    assert "tr=udp%3A%2F%2Ft1%3A1" in full and TM.magnet_ident(full) == info.ident, "the .torrent's trackers"
    opened = []
    monkeypatch.setattr(w, "_open_folder", lambda f: opened.append(f) or True)
    w._open_task_folder(st)
    folder = og_tmp / "dl" / "bt" / "ubuntu"
    folder.mkdir(parents=True)
    st.folder = str(folder)
    w._open_task_folder(st)
    assert opened == [w.s.bt_root(), str(folder)]


class _Proc:
    """A worker that is still alive until ``gone`` is set."""

    def __init__(self):
        self.gone = False

    def poll(self):
        return 0 if self.gone else None

    def wait(self, timeout=None):
        return 0


def test_remove_with_data_is_refused_and_touches_nothing(win, og_tmp, monkeypatch):
    """v0.26.2: 「删除任务和已下载的数据」 is retired - _remove_with_data refuses without asking, without
    cancelling a worker and without inspecting (or trashing) any data; the record and its files stay."""
    w = win
    root = og_tmp / "dl" / "bt"
    inc = root / ".incomplete" / H[:16]
    (inc / "ubuntu" / "sub").mkdir(parents=True)
    (inc / "ubuntu" / "a.part").write_bytes(b"a" * 10)
    (inc / "ubuntu" / "sub" / "big.iso").write_bytes(b"b" * 20)
    st = _bt_task(w, status=RUNNING)
    st.proc = _Proc()
    from cozone.engines import bt_storage

    monkeypatch.setattr(bt_storage, "task_paths", lambda ident: pytest.fail("must not inspect BT data paths"))
    monkeypatch.setattr(w.sched, "cancel", lambda tid: pytest.fail("must not cancel a worker"))
    monkeypatch.setattr(mwt.QMessageBox, "question", lambda *a, **k: pytest.fail("must not ask"))
    monkeypatch.setattr(trash, "_shell_recycle", lambda paths: pytest.fail("must not trash"))
    assert w._remove_with_data([st]) is False
    assert w._remove_with_data([]) is False
    assert w._bt_data_paths(st) == []
    assert st.proc.poll() is None and st.id in w.sched.tasks, "the worker and the record stay"
    assert (inc / "ubuntu" / "a.part").is_file() and (inc / "ubuntu" / "sub" / "big.iso").is_file()
    w._trash_after_stop([st], 0.0)                   # the post-stop hook never starts a data-removal worker
    assert (inc / "ubuntu" / "a.part").is_file()


def test_remove_with_data_asks_nothing_and_removes_nothing(win, monkeypatch):
    w = win
    st = _bt_task(w)
    monkeypatch.setattr(mwt.QMessageBox, "question", lambda *a, **k: pytest.fail("must not ask"))
    assert w._remove_with_data([st]) is False and st.id in w.sched.tasks
    assert w._remove_with_data([]) is False


# ====================================================================== 选择文件… / the metadata notice / the balloon
def _stored_multi(w, og_tmp, n=12):
    src = og_tmp / "src"
    src.mkdir(exist_ok=True)
    p = write_torrent(src, multi_torrent(n), f"m{n}.torrent")
    TM.store_torrent(p)
    return TM.read_torrent(p)


def test_no_metadata_notice_for_a_single_file_torrent(win, og_tmp):
    w = win
    src = og_tmp / "src"
    src.mkdir()
    p = write_torrent(src, torrent_bytes("one.iso", length=3 * GB))
    TM.store_torrent(p)
    info = TM.read_torrent(p)
    st = _bt_task(w, url=TM.magnet_uri(info), status=RUNNING)
    _transfer(w, st, state="metadata", peers=2, name="")
    _transfer(w, st, state="downloading", done=1, total=info.total, files=1, name=info.name)
    assert not [t for t in w.notices.texts() if t.startswith("已取到种子信息")], "nothing to choose from one file"


def test_bt_announces_nothing_no_metadata_notice_no_finished_balloon(win, og_tmp, monkeypatch):
    """v0.26.2: BT is search-only - _bt_meta_notice/_bt_done_notice/_bt_watch are no-ops, so a historical record
    raises no 「已取到种子信息」 notice, no 「选择文件」 action, no finished balloon and no folder tray route."""
    w = win
    info = _stored_multi(w, og_tmp)
    st = _bt_task(w, url=TM.magnet_uri(info), status=RUNNING)
    _transfer(w, st, state="metadata", peers=2, name="")
    _transfer(w, st, state="downloading", done=1, total=info.total, files=12, name=info.name)
    _transfer(w, st, state="downloading", done=2, total=info.total, files=12, name=info.name)
    assert not [t for t in w.notices.texts() if t.startswith("已取到种子信息")]
    assert w.notices.action_labels == []
    balloons = []
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: balloons.append((title, text)))
    w.s.tray_notify = True
    folder = og_tmp / "dl" / "bt" / info.name
    folder.mkdir(parents=True)
    st.folder = str(folder)
    st.status, st.message = DONE, "完成：12 个文件，5.9 GB（上传 0 MB）"
    w.bridge.changed.emit(st)
    QApplication.processEvents()
    assert balloons == [], "BT announces nothing"
    assert not (w._tray_route or "").startswith(mw_tray.TRAY_ROUTE_FOLDER), "no folder route for a BT record"
    opened = []
    monkeypatch.setattr(w, "_open_folder", lambda f: opened.append(f) or True)
    monkeypatch.setattr(w, "_show_from_tray", lambda *a: None)
    monkeypatch.setattr(w, "_show_attention", lambda *a, **k: None)
    w._balloon_clicked()
    assert opened == [], "clicking opens no BT folder"
    w.bridge.changed.emit(st)
    QApplication.processEvents()
    assert balloons == []


# ====================================================================== the file list
def _names(info):
    return BF.layout_names(info, r"D:\dl\bt", info.ident)[0]


def _stub_layout(info, root, incomplete):
    """The contract's stub policy (pad files and links not created, names as they are): the dialog's own logic is
    tested here, G2's naming rules in its own tests."""
    return TM.Layout([None if (f.pad or "l" in f.attr) else os.path.join(*f.path) for f in info.files])


@pytest.fixture
def stub_layout(monkeypatch):
    monkeypatch.setattr(TM, "safe_layout", _stub_layout)


def _check(model, node, on):
    model.setData(model.createIndex(node.row, 0, node), Qt.Checked if on else Qt.Unchecked, Qt.CheckStateRole)


def test_the_real_layout_names_what_gets_written(app):
    files = [(("e", "x.mp4"), GB), (("e", "X.MP4"), GB), (("d", ".pad", "1"), 100, "p")]
    info = TM.read_torrent(torrent_bytes("合集", files=files))
    names = _names(info)
    assert names[2] is None, "a pad file is never listed"
    assert names[0] != names[1] and len(BF.FileTreeModel(info, names).files) == 2, "two files, two names"


def test_a_layout_that_fails_refuses_in_chinese(app, monkeypatch):
    info = TM.read_torrent(torrent_bytes("合集", files=[(("a.mkv",), 10), (("b.mkv",), 20)]))

    def broken(*_a):
        raise RuntimeError("boom")

    monkeypatch.setattr(TM, "safe_layout", broken)
    names, problem = BF.layout_names(info, r"D:\dl\bt", info.ident)
    assert names == [["合集", "a.mkv"], ["合集", "b.mkv"]] and problem == "无法确定文件的保存位置（RuntimeError）"


def test_the_file_tree_is_tri_state_and_hides_pad_files(app, stub_layout):
    files = [(("d", "a.mkv"), 3 * GB), (("d", ".pad", "1"), 100, "p"), (("d", "b.srt"), 1000),
             (("e", "x.mp4"), GB), (("e", "x.mp4"), GB), (("长" * 120 + ".mkv",), 10)]
    info = TM.read_torrent(torrent_bytes("合集", files=files))
    m = BF.FileTreeModel(info, _names(info))
    top = m.root.children[0]
    assert top.name == "合集" and [c.name for c in top.children] == ["d", "e", "长" * 120 + ".mkv"]
    d = top.children[0]
    assert [c.name for c in d.children] == ["a.mkv", "b.srt"], "the pad file is not listed"
    assert [c.name for c in top.children[1].children] == ["x.mp4", "x.mp4"], "same names: two files"
    assert m.selection() is None and m.totals[:2] == (5, 5)
    _check(m, d.children[0], False)
    assert m.check_state(d) == Qt.PartiallyChecked and m.check_state(top) == Qt.PartiallyChecked
    assert m.selection() == [2, 3, 4, 5]
    _check(m, d, True)
    assert m.check_state(d) == Qt.Checked and m.selection() is None
    _check(m, top, False)
    assert m.totals[0] == 0 and m.check_state(top) == Qt.Unchecked
    assert m.flags(m.createIndex(d.row, 0, d)) & Qt.ItemIsAutoTristate


def test_the_files_dialog_filter_bulk_buttons_and_footer(app, stub_layout):
    files = [((f"ep{i:02d}.mkv",), GB) for i in range(10)] + [(("说明.txt",), 1000), (("cover.jpg",), 1000)]
    info = TM.read_torrent(torrent_bytes("动画", files=files))
    room = {"free": 120 * GB}
    dlg = BF.BtFilesDialog(info, r"D:\dl\bt", out_dir=r"D:\dl", reserve=2 * GB, ask_all=True,
                           free_space_fn=lambda p: (room["free"], 500 * GB))
    try:
        assert dlg.footer.text() == "已选 12 / 12 个文件，10 GB · 下载目录所在磁盘剩余 120 GB（保留 2 GB）"
        assert not dlg.warning and dlg.ok.isEnabled() and dlg.cb_all.isVisibleTo(dlg)
        dlg.select_none()
        assert dlg.footer.text().startswith("还没有选文件") and not dlg.ok.isEnabled()
        dlg.select_videos()
        assert dlg.selection() == list(range(10))
        dlg.filter.setText("ep0")
        dlg.invert()                                        # (only what the filter shows)
        assert dlg.selection() == []
        dlg.select_all()
        assert dlg.selection() == list(range(10))
        dlg.filter.setText("")
        dlg.invert()
        assert dlg.selection() == [10, 11]
        dlg.cb_all.setChecked(True)
        assert dlg.result_pick() == BF.Pick([10, 11], True)
    finally:
        dlg.deleteLater()
    small = BF.BtFilesDialog(info, r"E:\bt", out_dir=r"D:\dl", reserve=2 * GB, free_space_fn=lambda p: (5 * GB, 9 * GB))
    try:
        assert small.warning and "保存位置所在磁盘剩余 5 GB（保留 2 GB）：放不下" in small.footer.text()
        assert not small.cb_all.isVisibleTo(small) and small.ok.isEnabled()
    finally:
        small.deleteLater()


def test_the_footer_counts_the_reserve_and_the_margin(app, stub_layout):
    """「放不下」 exactly when what is left to write + 1 GB + 保留空间 is more than the drive has free."""
    info = TM.read_torrent(torrent_bytes("x", files=[(("a.mkv",), 3 * GB), (("b.mkv",), GB)]))
    reserve = 2 * GB
    need = 4 * GB + BF.DISK_MARGIN + reserve
    for free, warn in ((need, False), (need - 1, True), (need - BF.DISK_MARGIN, True), (need - reserve, True)):
        dlg = BF.BtFilesDialog(info, r"D:\dl\bt", out_dir=r"D:\dl", reserve=reserve,
                               free_space_fn=lambda p, f=free: (f, 900 * GB))
        try:
            assert dlg.warning is warn, (free, dlg.footer.text())
            assert ("放不下" in dlg.footer.text()) is warn
        finally:
            dlg.deleteLater()
    half = BF.BtFilesDialog(info, r"D:\dl\bt", out_dir=r"D:\dl", reserve=reserve, progress=[0.5, 0.0],
                            free_space_fn=lambda p: (need - int(1.5 * GB), 900 * GB))
    try:
        assert not half.warning, "a file half there needs only its other half"
    finally:
        half.deleteLater()


def test_fifty_thousand_files(app, monkeypatch):
    files = [((f"dir{i // 500:03d}", f"img_{i:05d}.jpg"), 1000) for i in range(50_000)]
    data = torrent_bytes("数据集", files=files, piece=16 * MIB)
    info = TM.read_torrent(data)
    real = TM.safe_layout
    monkeypatch.setattr(TM, "safe_layout", _stub_layout)
    t0 = time.perf_counter()
    dlg = BF.BtFilesDialog(info, r"D:\dl\bt", free_space_fn=lambda p: None)
    built = time.perf_counter() - t0
    try:
        t1 = time.perf_counter()
        dlg.select_none()
        dlg.select_all()
        bulk = time.perf_counter() - t1
        assert dlg.model.totals[:2] == (50_000, 50_000) and dlg.selection() is None
        assert built < 10 and bulk < 10, (built, bulk)
        print(f"50 000 files: dialog {built:.2f} s, 全不选 + 全选 {bulk:.2f} s")
    finally:
        dlg.deleteLater()
    # the real policy may refuse a torrent this big: the files are listed all the same, the reason shown, OK off
    monkeypatch.setattr(TM, "safe_layout", real)
    dlg = BF.BtFilesDialog(info, r"D:\dl\bt", free_space_fn=lambda p: None)
    try:
        assert dlg.model.totals[1] == 50_000
        if dlg.problem:
            assert "这个种子不能下载" in dlg.footer.text() and not dlg.ok.isEnabled()
    finally:
        dlg.deleteLater()


def test_file_progress_from_a_resume_file(app, og_tmp):
    piece = 16384
    files = [(("a.bin",), piece * 2), (("b.bin",), piece * 2)]
    info = TM.read_torrent(torrent_bytes("p", files=files, piece=piece))
    res = og_tmp / "r.fastresume"
    res.write_bytes(TM.bencode({b"pieces": bytes([1, 1, 0, 1])}))
    assert BF.file_progress(info, res) == [1.0, 0.5]
    res.write_bytes(TM.bencode({b"pieces": bytes([1])}))
    assert BF.file_progress(info, res) is None, "another torrent's resume data"
    m = BF.FileTreeModel(info, _names(info), progress=[1.0, 0.5])
    top = m.root.children[0]
    assert [m.data(m.createIndex(c.row, 2, c)) for c in top.children] == ["100%", "50%"]
    assert m.data(m.createIndex(top.row, 2, top)) == "75%"


# ====================================================================== 维护 → BT 未完成的数据
def test_maintenance_lists_unfinished_bt_data(win, og_tmp, monkeypatch):
    w = win
    root = og_tmp / "dl" / "bt"
    owned = root / ".incomplete" / H[:16]
    orphan = root / ".incomplete" / H2[:16]
    for d in (owned, orphan):
        d.mkdir(parents=True)
        (d / "x.part").write_bytes(b"x" * 2048)
    st = _bt_task(w)
    dlg = MD.MaintenanceDialog(w.s, lib=None, sched=w.sched, parent=w)
    try:
        assert dlg.wait_idle(15)
        assert dlg.height() >= 700 and not dlg.bt_box.isHidden()
        rows = {os.path.basename(r["path"]): r for r in dlg.bt_rows}
        assert set(rows) == {H[:16], H2[:16]} and rows[H[:16]]["task_id"] == st.id
        texts = {dlg.bt_table.item(r, 0).text(): [dlg.bt_table.item(r, c).text() for c in range(4)]
                 for r in range(dlg.bt_table.rowCount())}
        assert texts[H[:16]][2:] == ["ubuntu-24.04.iso", "有任务（排队中）"]
        assert texts[H2[:16]][3] == "没有对应的任务" and texts[H2[:16]][1] == "2.0 KB"
        assert "2 份" in dlg.bt_status.text() and "其中 1 份没有对应的任务" in dlg.bt_status.text()
        r_owned = [r for r in range(dlg.bt_table.rowCount()) if dlg.bt_table.item(r, 0).text() == H[:16]][0]
        dlg.bt_table.selectRow(r_owned)
        assert not dlg.btn_bt_trash.isEnabled() and dlg.trash_bt_selected() == 0
        r_orphan = 1 - r_owned
        dlg.bt_table.clearSelection()
        dlg.bt_table.selectRow(r_orphan)
        assert dlg.btn_bt_trash.isEnabled()
        monkeypatch.setattr(dlg, "_ask", lambda title, text: True)
        monkeypatch.setattr(trash, "_shell_recycle", lambda paths: [os.remove(p) for p in paths] and 0)
        monkeypatch.setattr(trash, "recycle_guard", lambda p, size=None, _cache=None: None)
        assert dlg.trash_bt_selected() == 1
        assert dlg.wait_idle(15) and dlg.wait_idle(15)
        assert not orphan.exists() and (owned / "x.part").is_file()
        assert [os.path.basename(r["path"]) for r in dlg.bt_rows] == [H[:16]]
        assert dlg.last_bt_trash["files"] == 1 and not dlg.last_bt_trash["failed"]
    finally:
        dlg.close()
        dlg.deleteLater()


def test_maintenance_with_a_fake_list_partials(win, og_tmp, monkeypatch):
    from cozone.engines import bt_storage

    w = win
    st = _bt_task(w, status=PAUSED)
    root = og_tmp / "dl" / "bt"
    a, b = root / ".incomplete" / H[:16], root / ".incomplete" / ("e" * 16)
    for d in (a, b):
        d.mkdir(parents=True)
    calls = []

    def fake(roots, live):
        calls.append((list(roots), dict(live)))
        return [{"path": str(a), "hash": H, "size": 5 * GB, "task_id": live.get(H)},
                {"path": str(b), "hash": "e" * 16, "size": 1024, "task_id": None}]

    monkeypatch.setattr(bt_storage, "list_partials", fake)
    dlg = MD.MaintenanceDialog(w.s, lib=None, sched=w.sched, parent=w)
    try:
        assert dlg.wait_idle(15)
        assert calls and calls[-1][0] == [w.s.bt_root()] and calls[-1][1] == {H: st.id}
        cells = [[dlg.bt_table.item(r, c).text() for c in range(4)] for r in range(dlg.bt_table.rowCount())]
        assert cells == [[H[:16], "5.0 GB", "ubuntu-24.04.iso", "有任务（已暂停）"],
                         ["e" * 16, "1.0 KB", "—", "没有对应的任务"]]
        opened = []
        monkeypatch.setattr(dlg, "_open_folder", lambda f: opened.append(f))
        dlg.bt_table.selectRow(1)
        dlg.btn_bt_open.click()
        assert opened == [str(b)] and dlg.btn_bt_trash.isEnabled()
        monkeypatch.setattr(dlg, "_ask", lambda title, text: False)
        assert dlg.trash_bt_selected() == 0 and b.is_dir(), "no: nothing moved"
    finally:
        dlg.close()
        dlg.deleteLater()


def test_maintenance_without_bt_data_is_as_before(win):
    dlg = MD.MaintenanceDialog(win.s, lib=None, sched=win.sched, parent=win)
    try:
        assert dlg.wait_idle(15)
        assert (dlg.width(), dlg.height()) == (780, 560) and dlg.bt_box.isHidden()
        assert [dlg.tabs.tabText(i) for i in range(dlg.tabs.count())] == ["存储占用", "清理", "诊断"]
    finally:
        dlg.close()
        dlg.deleteLater()


def test_storage_fallback_skips_the_bt_folder(og_tmp):
    root = og_tmp / "dl"
    (root / "bt" / "show").mkdir(parents=True)
    (root / "bt" / "show" / "ep01.mkv").write_bytes(b"v" * 100)
    (root / "x" / "nasa").mkdir(parents=True)
    (root / "x" / "nasa" / "20240101_1_1.jpg").write_bytes(b"j" * 10)
    assert [r["name"] for r in MD.usage_fallback(root)] == ["x"]


def test_safe_bt_paths_never_reach_beyond_the_root(og_tmp):
    root = og_tmp / "bt"
    inside = root / "a"
    inside.mkdir(parents=True)
    out = og_tmp / "dl"
    out.mkdir()
    assert MD.safe_bt_paths([inside, root, og_tmp, out, og_tmp / "missing", inside / "x"], [root], keep=[out]) \
        == [os.path.normpath(str(inside))]
    holder = root / "holder"
    (holder / "dl").mkdir(parents=True)
    assert MD.safe_bt_paths([holder], [root], keep=[holder / "dl"]) == [], "never a folder holding the download dir"


def test_a_junction_inside_torrent_data_is_never_followed(og_tmp, monkeypatch):
    """A junction in a torrent's folder (made by hand, or by a bad torrent's tool) points at the user's files: they
    are neither listed nor moved to the Recycle Bin, and the junction itself is no data to trash."""
    import _winapi

    root = og_tmp / "bt"
    data = root / ".incomplete" / H[:16]
    (data / "sub").mkdir(parents=True)
    (data / "sub" / "part.bin").write_bytes(b"p" * 10)
    mine = og_tmp / "Documents"
    (mine / "deep").mkdir(parents=True)
    (mine / "deep" / "thesis.docx").write_bytes(b"keep")
    link = data / "sub" / "docs"
    _winapi.CreateJunction(str(mine), str(link))
    assert os.path.isdir(link / "deep")
    files, folders = MD.expand_files([str(data)])
    assert files == [str(data / "sub" / "part.bin")]
    assert not [d for d in folders if "docs" in d]
    assert MD.safe_bt_paths([link], [root]) == [], "a junction is never handed to the Recycle Bin"
    gone = []
    monkeypatch.setattr(trash, "_shell_recycle", lambda paths: [gone.append(p) or os.remove(p) for p in paths] and 0)
    monkeypatch.setattr(trash, "recycle_guard", lambda p, size=None, _cache=None: None)
    res = MD.trash_bt_data(MD.safe_bt_paths([data], [root]))
    assert gone == [str(data / "sub" / "part.bin")] and res["files"] == 1
    assert (mine / "deep" / "thesis.docx").read_bytes() == b"keep" and os.path.isdir(link)


def test_trashed_bt_data_takes_its_empty_incomplete_folder_along(og_tmp, monkeypatch):
    """Once the files are in the Recycle Bin the folders left empty go - the .incomplete folder too, also when the
    paths come as an iterator (they are read twice); a folder that still holds anything stays."""
    import shutil

    root = og_tmp / "bt"
    one, two = root / ".incomplete" / H[:16], root / ".incomplete" / H2[:16]
    for d in (one, two):
        (d / "show").mkdir(parents=True)
        (d / "show" / "b.mkv").write_bytes(b"b" * 100)
    bin_ = og_tmp / "bin"
    bin_.mkdir()
    monkeypatch.setattr(trash, "_shell_recycle",
                        lambda paths: [shutil.move(p, bin_ / f"{len(os.listdir(bin_))}.bin") for p in paths] and 0)
    monkeypatch.setattr(trash, "recycle_guard", lambda p, size=None, _cache=None: None)
    res = MD.trash_bt_data(p for p in MD.safe_bt_paths([one], [root]))
    assert res["files"] == 1 and not one.exists() and (two / "show" / "b.mkv").is_file()
    assert (root / ".incomplete").is_dir(), "it still holds the other torrent's data"
    res = MD.trash_bt_data(iter(MD.safe_bt_paths([two], [root])))
    assert res["files"] == 1 and not (root / ".incomplete").exists() and root.is_dir()
    assert len(os.listdir(bin_)) == 2, "every file went to the Recycle Bin"


def test_maintenance_rechecks_the_owner_before_trashing(win, og_tmp, monkeypatch):
    """The list was made before a task for the same torrent was added again: 移到回收站 leaves its data alone."""
    w = win
    root = og_tmp / "dl" / "bt"
    orphan = root / ".incomplete" / H2[:16]
    orphan.mkdir(parents=True)
    (orphan / "x.part").write_bytes(b"x" * 100)
    dlg = MD.MaintenanceDialog(w.s, lib=None, sched=w.sched, parent=w)
    try:
        assert dlg.wait_idle(15) and [r["task_id"] for r in dlg.bt_rows] == [None]
        _bt_task(w, url=f"magnet:?xt=urn:btih:{H2}&dn=again")       # (added while the window was open)
        dlg.bt_table.selectRow(0)
        monkeypatch.setattr(dlg, "_ask", lambda title, text: pytest.fail("nothing may be offered for trashing"))
        monkeypatch.setattr(trash, "_shell_recycle", lambda paths: pytest.fail("nothing may be trashed"))
        assert dlg.trash_bt_selected() == 0
        assert dlg.wait_idle(15) and (orphan / "x.part").is_file()
        assert dlg.bt_rows and dlg.bt_rows[0]["task_id"] is not None, "listed again, with its task"
    finally:
        dlg.close()
        dlg.deleteLater()


def test_the_taller_maintenance_window_fits_a_small_screen(win, monkeypatch):
    class _Screen:
        def __init__(self, h):
            self.h = h

        def availableGeometry(self):  # noqa: N802 - Qt's name
            from PySide6.QtCore import QRect

            return QRect(0, 0, 1366, self.h)

    dlg = MD.MaintenanceDialog(win.s, lib=None, sched=win.sched, parent=None)
    try:
        for avail, want in ((1040, MD.BT_HEIGHT), (728, 728 - MD.BT_FRAME), (600, 560)):
            monkeypatch.setattr(MD.QGuiApplication, "primaryScreen", staticmethod(lambda a=avail: _Screen(a)))
            assert dlg._fit_height(MD.BT_HEIGHT) == want, avail
    finally:
        dlg.close()
        dlg.deleteLater()


# ====================================================================== filters, archive, subscriptions
def test_platform_filter_and_archive(win, monkeypatch):
    w = win
    labels = [w.filter_platform.itemText(i) for i in range(w.filter_platform.count())]
    from cozone.core import platforms as PF          # (v0.17: the platforms added since stand after YouTube)
    # v0.26.2: BT is search-only and no longer a filterable platform - the combo lists the web platforms only
    assert not any("BT" in t or "磁力" in t for t in labels)
    new = [PF.label(k) for k in PF.ADDED]
    assert labels[-1 - len(new):] == ["YouTube"] + new
    st = _bt_task(w)
    x = w.sched.add(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=w.s.out_dir))
    QApplication.processEvents()
    w.filter_platform.setCurrentIndex(labels.index("X / Twitter"))
    assert [w.proxy.task_at(r).id for r in range(w.proxy.rowCount())] == [x.id], "the BT record is not a web platform"
    from cozone.gui import task_archive as TA

    st.status, st.ended = DONE, time.time()
    assert TA.append_archive([st.to_dict()])
    dlg = TA.ArchiveDialog(w)
    try:
        cell = dlg.table.item(0, 1)
        from cozone.gui import theme
        assert cell.text() == "BT / 磁力" and not cell.icon().isNull()
        assert cell.foreground().color() == theme.token("text")
        monkeypatch.setattr(TA, "QMenu", _Menu)
        dlg._context_menu(dlg.table.visualItemRect(dlg.table.item(0, 2)).center())
        texts = [a.text() for a in _Menu.last.actions()]
        assert "复制磁力链接" in texts and "在浏览器打开链接" not in texts
    finally:
        dlg.deleteLater()


def test_youtube_subscriptions_and_magnets(win):
    w = win
    w._open_subscriptions()
    dlg = w._subs_dlg
    try:
        new, existing, bad = dlg.add_links("https://www.youtube.com/@LinusTechTips/videos\n"
                                           "https://www.youtube.com/playlist?list=PLBB231211A4F62143\n" + MAGNET)
        assert (new, existing, bad) == (2, 0, 1) and dlg.last_rejected[MAGNET] == "磁力链接 / 种子不能订阅"
        names = [dlg.table.item(r, 2).text() for r in range(dlg.table.rowCount())]
        assert "@LinusTechTips" in names and "PLBB231211A4F62143" in names
        sub = next(s for s in w.subs.items if s.kind == "profile")
        assert sub.ident == "@linustechtips" and sub.name == "@linustechtips", "the key's spelling is kept"
        labels = [dlg.platform_filter.itemText(i) for i in range(dlg.platform_filter.count())]
        assert "YouTube（2）" in labels and "BT / 磁力" not in labels
        index = labels.index("YouTube（2）")
        assert dlg.platform_filter.itemData(index) == "youtube"
    finally:
        dlg.close()
    from cozone.gui import mw_subscriptions as MS

    assert MS.SubscriptionsMixin._relink_ask("youtube", "collection", "PLa", "PLb") == MS.RELINK_ASK_YT_LIST
    assert "另一个播放列表" in MS.RELINK_ASK_YT_LIST.format(old="PLa", new="PLb")
    st = _bt_task(w)
    assert w._subscribe_judgement(st)[1] == "磁力链接 / 种子不能订阅"


def test_youtube_rows_use_the_contract_colour(win):
    w = win
    st = w.sched.add(TaskSpec(url="https://www.youtube.com/@LinusTechTips", platform="youtube", kind="profile",
                              out_dir=w.s.out_dir))
    QApplication.processEvents()
    assert _cell(w, st, 0) == "YouTube" and _cell(w, st, 0, Qt.ForegroundRole) == ui_color("youtube")
    assert _cell(w, st, TMOD.COL_TARGET) == "@LinusTechTips", "the @handle as the link spells it (as 订阅 shows it)"


def test_a_youtube_handle_keeps_its_spelling_until_the_first_file(win, og_tmp):
    w = win
    st = w.sched.add(TaskSpec(url="https://www.youtube.com/@%E5%B0%8F%E6%98%8EChannel/videos", platform="youtube",
                              kind="profile", out_dir=w.s.out_dir))
    QApplication.processEvents()
    assert _cell(w, st, TMOD.COL_TARGET) == "@小明Channel", "percent-decoded, its own case"
    folder = og_tmp / "dl" / "youtube" / "小明的频道"
    folder.mkdir(parents=True)
    st.folder = str(folder)
    assert _cell(w, st, TMOD.COL_TARGET) == "小明的频道", "once a file is saved: the channel's folder"
    vid = w.sched.add(TaskSpec(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", platform="youtube", kind="single",
                               out_dir=w.s.out_dir))
    QApplication.processEvents()
    assert _cell(w, vid, TMOD.COL_TARGET) == "dQw4w9WgXcQ" and TMOD.yt_handle(vid.spec.url, None) == ""


def test_names_lose_zero_width_and_c1_characters_too(app):
    """Besides direction overrides and control characters: zero-width spaces, word joiners, a BOM and C1 controls show
    as �; ZWNJ / ZWJ stay (emoji, many scripts)."""
    zwsp, wj, bom, nel, zwj = chr(0x200B), chr(0x2060), chr(0xFEFF), chr(0x85), chr(0x200D)
    shown = BF.display_name("a" + zwsp + "b" + wj + "c" + bom + "d" + nel + "e" + zwj + "f")
    assert shown == "a�b�c�d�e" + zwj + "f"
    assert BF.display_name("普通的名字 (1080p).mkv") == "普通的名字 (1080p).mkv"


def test_the_log_the_archive_and_maintenance_neutralise_a_disguised_name(win, og_tmp):
    """A magnet link pasted raw (its dn with a right-to-left override) and a state file's name: the archive's 链接
    cell and 维护's 所属任务 show it as ; web links stay as they are. v0.26.2: the log pane / task_log_text keep the
    link unredacted (「复制日志（已脱敏）」 is what scrubs it), so the 链接 line shows the raw magnet as pasted."""
    from cozone.gui.task_archive import ArchiveDialog

    w = win
    rlo = chr(0x202E)
    url = f"magnet:?xt=urn:btih:{H2}&dn=movie{rlo}4pm.exe"
    st = _bt_task(w, url=url, status=PAUSED)
    assert mwt.task_log_text(st).splitlines()[0] == f"链接：{url}", "the log keeps the link unredacted"
    # the log pane below the list: the same raw 链接 line for the magnet and for a web task
    xt = w.sched.add(TaskSpec(url=f"https://x.com/nasa?q={rlo}", platform="x", kind="profile", out_dir=w.s.out_dir))
    QApplication.processEvents()
    for t in (st, xt):
        w.table.clearSelection()
        w.table.selectRow(w.proxy.mapFromSource(w.model.index(w.model._index[t.id], 0)).row())
        QApplication.processEvents()
        w._show_log()
        assert w._log_task_id == t.id and w.log.toPlainText().splitlines()[0] == f"链接：{t.spec.url}"
    assert ArchiveDialog._row_text({"spec": {"platform": "bt", "url": url}})[2] == url.replace(rlo, "�")
    web = f"https://x.com/nasa?q={rlo}"
    assert ArchiveDialog._row_text({"spec": {"platform": "x", "url": web}})[2] == web, "the old platforms: as before"
    ident = "e" * 40
    inc = og_tmp / "dl" / "bt" / ".incomplete" / ident[:16]
    inc.mkdir(parents=True)
    TM.save_state(ident, name=f"secret{rlo}gpj.scr", root=str(og_tmp / "dl" / "bt"), incomplete=str(inc))
    dlg = MD.MaintenanceDialog(w.s, lib=None, sched=w.sched, parent=w)
    try:
        assert dlg.wait_idle(15)
        owners = [dlg.bt_table.item(r, 2).text() for r in range(dlg.bt_table.rowCount())]
        assert owners == ["secret�gpj.scr"], owners
    finally:
        dlg.close()
        dlg.deleteLater()


def test_maintenance_offers_the_leftovers_of_a_finished_torrent(win, og_tmp, monkeypatch):
    """A finished torrent's .incomplete folder holds only what was fetched of files deselected late: 移到回收站 is
    offered for it (the finished files are elsewhere); a torrent that is started again meanwhile is left alone."""
    w = win
    root = og_tmp / "dl" / "bt"
    done_inc, run_inc = root / ".incomplete" / H[:16], root / ".incomplete" / H2[:16]
    for d in (done_inc, run_inc):
        (d / "show").mkdir(parents=True)
        (d / "show" / "b.mkv").write_bytes(b"b" * 4096)
    done = _bt_task(w, status=DONE)
    running = _bt_task(w, url=f"magnet:?xt=urn:btih:{H2}&dn=other", status=RUNNING)
    dlg = MD.MaintenanceDialog(w.s, lib=None, sched=w.sched, parent=w)
    try:
        assert dlg.wait_idle(15)
        rows = {Path(r["path"]).name: i for i, r in enumerate(dlg.bt_rows)}
        assert set(rows) == {H[:16], H2[:16]}
        i_done, i_run = rows[H[:16]], rows[H2[:16]]
        assert dlg.bt_table.item(i_done, 3).text() == "有任务（完成）"
        assert dlg.bt_table.item(i_done, 3).toolTip() == MD.BT_DONE_TIP
        assert dlg.bt_table.item(i_run, 3).toolTip() == MD.BT_OWNED_TIP
        dlg.bt_table.selectRow(i_run)
        assert not dlg.btn_bt_trash.isEnabled() and dlg.trash_bt_selected() == 0
        dlg.bt_table.clearSelection()
        dlg.bt_table.selectRow(i_done)
        assert dlg.btn_bt_trash.isEnabled()
        # started again meanwhile (重试 / 选择文件): its data is in use now
        done.status = QUEUED
        monkeypatch.setattr(dlg, "_ask", lambda title, text: pytest.fail("nothing may be offered for trashing"))
        assert dlg.trash_bt_selected() == 0 and (done_inc / "show" / "b.mkv").is_file()
        assert dlg.wait_idle(15)
        done.status = DONE
        dlg.scan_bt()
        assert dlg.wait_idle(15)
        dlg.bt_table.clearSelection()
        dlg.bt_table.selectRow({Path(r["path"]).name: i for i, r in enumerate(dlg.bt_rows)}[H[:16]])
        asked = []
        monkeypatch.setattr(dlg, "_ask", lambda title, text: asked.append(text) or True)
        monkeypatch.setattr(trash, "_shell_recycle", lambda paths: [os.remove(p) for p in paths] and 0)
        monkeypatch.setattr(trash, "recycle_guard", lambda p, size=None, _cache=None: None)
        assert dlg.trash_bt_selected() == 1
        assert dlg.wait_idle(15) and dlg.wait_idle(15)
        assert asked == [MD.BT_TRASH_ASK.format(n=1, size="4.0 KB")]
        assert not done_inc.exists() and (run_inc / "show" / "b.mkv").is_file()
        assert [Path(r["path"]).name for r in dlg.bt_rows] == [H2[:16]]
    finally:
        dlg.close()
        dlg.deleteLater()
    assert running.status == RUNNING

"""v0.14 / v1.0 end to end, BT on COZONE Studio: stopping a torrent - StudioWindow + StudioHost, the real Scheduler
and real ``--worker`` children running the libtorrent engine against seeders on 127.0.0.1
(harness: test_v014_e2e_bt.BtWorld).

* T3 暂停 while it downloads shows 「暂停中…（保存续传点）」 and ends PAUSED with its size and share; 继续 fetches at
  most about one piece again (no full check, the bytes counted once).  Quitting StudioWindow with a torrent running
  asks the Studio exit confirmation, ``stop_long('exit')`` runs within 8.5 s, the task comes back QUEUED / interrupted
  with its snapshot; a new StudioWindow on the same %APPDATA% restores it and finishes it.  ``taskkill /T`` of the
  worker mid-download: 「BT 下载进程意外退出」, a TRANSIENT retry that goes on from the data on disk, never a platform
  failure.
* T4 「删除任务和已下载的数据」 of a running torrent: the worker leaves through the stop protocol first (within 8 s),
  then every file goes to the (fake) Recycle Bin - nothing is deleted; removing an unfinished torrent keeping its
  files: 维护 lists its data as 「没有对应的任务」 and 移到回收站 there empties it.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

import bt_local as BL
import native_deps
from cozone.core import scheduler as S
from cozone.core import torrent_meta as TM
from cozone.core import trash
from cozone.core.scheduler import PAUSED, QUEUED, RUNNING, STOP_NOTES
from cozone.core.settings import tasks_file
from cozone.gui import task_model as TMOD
from test_v014_e2e_bt import BtWorld, bt_tasks, cell, files_below, logs, pump, wait_done
from tests import qt_helpers

pytestmark = [native_deps.requires_libtorrent, pytest.mark.bt_open]
MB = BL.MB


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    wd = BtWorld(og_tmp, fresh_appdata, monkeypatch)
    yield wd
    wd.close()


def _again(st, info, saved: int) -> int:
    """Bytes the attempt that finished ``st`` fetched again of what an earlier one had saved (``saved``)."""
    return int(st.xfer_got) - (int(info.total) - int(saved))


# ====================================================================== T3
def test_t3_pause_and_resume_fetch_at_most_one_piece_again(world):
    wd = world
    data, src = wd.swarm.torrent({"big/a.bin": 24 * MB}, "big", piece=1 * MB, up_kb=3072)
    info = TM.read_torrent(data)
    w = wd.start()
    (st,) = wd.add(wd.swarm.magnet(data))
    assert pump(lambda: st.status == RUNNING and st.xfer_done >= 6 * MB, 60), (st.status, st.message)
    assert wd.pause_tasks([st]) == 1
    assert st.message == STOP_NOTES["pause"] == "暂停中…（保存续传点）"
    assert cell(w, st, TMOD.COL_INFO) == "暂停中…（保存续传点）"
    assert pump(lambda: st.status == PAUSED, 15), (st.status, st.message)
    text = logs(st)
    assert "已按要求停止（暂停）" in text and "强制结束" not in text, text[-1500:]
    snap = dict(st.xfer)
    assert 0 < snap["done"] < snap["total"] == info.total, snap
    assert re.fullmatch(r"\d+(\.\d+)?MB/24\.0MB", cell(w, st, TMOD.COL_FILES)), cell(w, st, TMOD.COL_FILES)
    assert 0.0 < st.display_progress() < 1.0
    saved = TM.load_state(info.ident)["done"]
    assert TM.resume_path(info.ident).is_file() and saved > 0
    assert wd.resume_tasks([st]) == 1
    wait_done(st)
    assert _again(st, info, saved) <= info.piece_length, f"{_again(st, info, saved)} bytes fetched again"
    assert st.bytes_done <= info.total + info.piece_length, "the bytes are counted once"
    assert "对不上" not in logs(st), "the resume data was taken: no full check"
    assert BL.digest(Path(w.s.bt_root()) / "big" / "a.bin") == BL.digest(src / "big" / "a.bin")


def test_t3_the_exit_saves_the_resume_point_and_the_next_start_goes_on(world, monkeypatch):
    wd = world
    data, src = wd.swarm.torrent({"big/a.bin": 24 * MB}, "big", piece=1 * MB, up_kb=3072)
    info = TM.read_torrent(data)
    w = wd.start(restore_tasks=True)
    (st,) = wd.add(wd.swarm.magnet(data))
    assert pump(lambda: st.status == RUNNING and st.xfer_done >= 6 * MB, 60), (st.status, st.message)
    proc = st.proc
    app_inst = QApplication.instance()
    assert app_inst is not None
    monkeypatch.setattr(app_inst, "quit", lambda: None)
    w.show()
    t0 = time.monotonic()
    w.quit_app(force=False)
    took = time.monotonic() - t0
    title, body = wd.asked[-1]
    assert title == "确认退出" and "1 个活跃传输" in body and "保存进度后退出" in body, wd.asked[-1]
    assert 0 < took < 8.5, took
    assert pump(lambda: proc.poll() is not None, 10), "the worker is gone after the exit"
    assert st.status == QUEUED and st.interrupted, (st.status, st.interrupted, st.message)
    assert "已按要求停止（退出）" in logs(st) and "已保存续传点：下次启动时接着下载" in logs(st)
    snap = dict(st.xfer)
    assert 0 < snap["done"] < snap["total"] == info.total, snap
    saved = TM.load_state(info.ident)["done"]
    assert TM.resume_path(info.ident).is_file() and saved > 0
    stored = json.loads(tasks_file().read_text("utf-8"))
    assert [t["xfer"]["done"] for t in stored if t["spec"]["platform"] == "bt"] == [snap["done"]]
    # the next start on the same %APPDATA%: the task is back with its size and share, and finishes
    wd.stop()
    w2 = wd.start(restore_tasks=True)
    (st2,) = bt_tasks(w2)
    assert st2.status == QUEUED and st2.xfer == snap
    assert cell(w2, st2, TMOD.COL_FILES) == f"{TMOD.size_short(snap['done'])}/24.0MB"
    w2.host.set_paused(False)
    wait_done(st2)
    assert _again(st2, info, saved) <= info.piece_length, f"{_again(st2, info, saved)} bytes fetched again"
    assert BL.digest(Path(w2.s.bt_root()) / "big" / "a.bin") == BL.digest(src / "big" / "a.bin")
    assert wd.notice.shown == 1, "a restored torrent never shows the notice"


def test_t3_a_killed_worker_is_retried_and_goes_on(world, monkeypatch):
    monkeypatch.setattr(S, "RETRY_DELAY", 1.0)
    wd = world
    data, src = wd.swarm.torrent({"big/a.bin": 24 * MB}, "big", piece=512 * 1024, up_kb=3072)
    info = TM.read_torrent(data)
    w = wd.start(auto_retry=2)
    (st,) = wd.add(wd.swarm.magnet(data))
    assert pump(lambda: st.status == RUNNING and st.xfer_done >= 6 * MB, 60), (st.status, st.message)
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(st.proc.pid)], capture_output=True)
    assert pump(lambda: "BT 下载进程意外退出" in logs(st), 20), logs(st)[-1500:]
    assert pump(lambda: st.retries == 1 and st.status in (QUEUED, RUNNING), 20), (st.status, st.message)
    wait_done(st)
    assert re.search(
        r"失败，1 秒后自动重试（1/2）：BT 下载进程意外退出",
        logs(st) + "\n".join(wd.lines(st)),
    ), logs(st)[-1500:]
    assert st.xfer_got <= info.total - 3 * MB, "it went on from the data on disk (libtorrent checked it)"
    assert BL.digest(Path(w.s.bt_root()) / "big" / "a.bin") == BL.digest(src / "big" / "a.bin")
    assert not w.sched._failures.get("bt") and "平台多次失败" not in "\n".join(wd.notice_texts())


# ====================================================================== T4
def test_t4_delete_with_data_stops_the_worker_first_then_trashes_every_file(world):
    wd = world
    data, _src = wd.swarm.torrent(
        {"pack/a.mkv": 16 * MB, "pack/b.mkv": 8 * MB},
        "pack",
        piece=512 * 1024,
        up_kb=2048,
    )
    info = TM.read_torrent(data)
    w = wd.start()
    root = Path(w.s.bt_root())
    inc = root / TM.INCOMPLETE_DIR / info.ident[:16]
    (st,) = wd.add(wd.swarm.magnet(data))
    assert pump(lambda: st.status == RUNNING and st.xfer_done >= 3 * MB, 60), (st.status, st.message)
    proc = st.proc
    before = files_below(inc)
    assert before, "partial files are there"
    alive: list[bool] = []  # (the worker, each time the Recycle Bin is handed files)
    fake_bin = trash._shell_recycle
    world.mp.setattr(trash, "_shell_recycle", lambda paths: alive.append(proc.poll() is None) or fake_bin(paths))
    t0 = time.monotonic()
    assert wd.remove_with_data([st])
    title, text = wd.asked[-1]
    assert title == "删除任务和已下载的数据" and str(inc) in text
    assert st.id not in w.sched.tasks and not bt_tasks(w)
    assert pump(lambda: proc.poll() is not None, 9), "the worker leaves through the stop protocol"
    assert time.monotonic() - t0 <= 8.5
    assert "已按要求停止（取消）" in logs(st) and "强制结束" not in logs(st), logs(st)[-1500:]
    assert pump(lambda: any(t.startswith("已删除 1 个 BT 任务：") for t in wd.notice_texts()), 30), wd.notice_texts()
    assert not inc.exists() and not (root / TM.INCOMPLETE_DIR).exists()
    assert alive and not any(alive), "the files go to the Recycle Bin only once the worker is gone"
    moved = sorted(Path(p).name for p in wd.trashed)
    assert set(Path(p).name for p in before) <= set(moved), (before, moved)
    assert len(list(wd.bin.iterdir())) == len(wd.trashed), "every file is in the Recycle Bin, none deleted"
    assert f"已删除 1 个 BT 任务：{len(wd.trashed)} 个文件移到了回收站" in wd.notice_texts()


def test_t4_remove_keeping_the_files_then_maintenance_trashes_the_orphan(world):
    wd = world
    data, _src = wd.swarm.torrent({"pack/a.mkv": 16 * MB}, "pack", piece=512 * 1024, up_kb=2048, seed=2)
    info = TM.read_torrent(data)
    w = wd.start()
    root = Path(w.s.bt_root())
    inc = root / TM.INCOMPLETE_DIR / info.ident[:16]
    (st,) = wd.add(wd.swarm.magnet(data))
    assert pump(lambda: st.status == RUNNING and st.xfer_done >= 3 * MB, 60), (st.status, st.message)
    proc = st.proc
    wd.remove_tasks([st])  # Studio TransfersPage removal (keeps files on disk)
    assert pump(lambda: proc.poll() is not None, 9) and st.id not in w.sched.tasks
    kept = files_below(inc)
    assert kept == ["pack/a.mkv"] and not wd.trashed, "the files stay"
    dlg = wd.maintenance()
    try:
        assert [(Path(r["path"]).name, r["task_id"]) for r in dlg.bt_rows] == [(info.ident[:16], None)]
        cells = [dlg.bt_table.item(0, c).text() for c in range(4)]
        assert cells[0] == info.ident[:16] and cells[2] == "pack" and cells[3] == "没有对应的任务", cells
        dlg.bt_table.selectRow(0)
        assert dlg.btn_bt_trash.isEnabled() and dlg.trash_bt_selected() == 1
        assert dlg.wait_idle(20) and dlg.wait_idle(20)
        assert not dlg.bt_rows and dlg.last_bt_trash["files"] == 1 and not dlg.last_bt_trash["failed"]
    finally:
        dlg.close()
        dlg.deleteLater()
    assert not inc.exists() and not (root / TM.INCOMPLETE_DIR).exists()
    assert [Path(p).name for p in wd.trashed] == ["a.mkv"] and len(list(wd.bin.iterdir())) == 1

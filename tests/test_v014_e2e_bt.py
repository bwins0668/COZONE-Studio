"""v0.14 / v1.0 end to end, BT on COZONE Studio: an offscreen StudioWindow + StudioHost, the real Scheduler and the
real ``python -m cozone --worker`` children running libtorrent, against seeders and an HTTP tracker on 127.0.0.1 in
this process.  Only the outside world is fake: the swarm (tests/bt_local.py: Seeder, MiniTracker), the Recycle Bin
(core/trash's shell call moves the files into a folder of the test) and - in test_v014_e2e_bt_gate.py - the free space.

* T1 a magnet pasted into Studio's CapturePage (share text): 「BT / 磁力下载须知」 once - never again on the restart -,
  the metadata over ut_metadata, stored .torrent, the real file list via BtFilesDialog, ``Scheduler.restart`` with two
  of the four files, live Studio Transfers / OmniBar telemetry while it runs, DONE 「完成：2 个文件，X（上传 Y）」, only
  the chosen files in <BT 根目录>\\<名字> (byte-identical), no .parts file; the partial data of the deselected files
  stays in .incomplete (nothing is deleted on its own), 维护 lists it with its finished task and moves it to the Recycle
  Bin; the library and 清理 never see the BT folder;
* T2 a multi-file hybrid .torrent dropped on StudioWindow: stored .torrent copy survives deleting the source file, the
  real file list (pad files hidden, 只要视频), only the videos arrive; the same torrent pasted as a base32 magnet
  meanwhile is skipped as already in the queue;
* T7 a custom BT folder: a torrent that started keeps its pinned root after ControlCenterPage changes the folder, one
  that never started follows the new folder.

The harness (:class:`BtWorld`) is shared with test_v014_e2e_bt_stop.py (T3 / T4) and test_v014_e2e_bt_gate.py
(T5 / T6).  Every libtorrent session of this process comes from the production factory (loopback only, audited after
each test); the workers inherit ``OG_BT_LOOPBACK=1`` from tests/conftest.py, so theirs are refused anything else.
"""
from __future__ import annotations

import os
import re
import shutil
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox

import bt_local as BL
import native_deps
from cozone.core import cleanup as C
from cozone.core import torrent_meta as TM
from cozone.core import trash
from cozone.core.scheduler import BT_STOP_GRACE, DONE, PAUSED, QUEUED, RUNNING
from cozone.core.settings import Settings, app_dir
from cozone.core.task_state import GB
from cozone.engines import bt_session, bt_storage
from cozone.gui import bt_files_dialog as BF
from cozone.gui import bt_notice
from cozone.gui import maintenance_dialog as MD
from cozone.gui import task_model as TMOD
from cozone.gui.studio import widgets_dialogs as WD
from cozone.gui.studio.media_focus import reset_media_focus_for_tests
from cozone.gui.studio.transfers_model import _human_task_title
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers

pytestmark = [native_deps.requires_libtorrent, pytest.mark.bt_open]
MB = BL.MB


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


# ====================================================================== the harness
def pump(pred, timeout: float = 60.0, step: float = 0.02) -> bool:
    """Process the window's events until ``pred()`` (or ``timeout`` seconds)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(step)
    QApplication.processEvents()
    return pred()


def logs(st) -> str:
    return "\n".join(m for _, _, m in list(st.logs))


def bt_tasks(w: StudioWindow) -> list:
    return [t for t in list(w.sched.tasks.values()) if t.spec.platform == "bt"]


def cell(w: StudioWindow, st, col: int, role=Qt.DisplayRole):
    w.page_transfers.refresh()
    m = TMOD.TaskModel()
    m.upsert(st)
    return m.data(m.index(0, col), role)


def files_below(folder: Path) -> list[str]:
    return sorted(str(p.relative_to(folder)).replace("\\", "/") for p in Path(folder).rglob("*") if p.is_file())


def drop_files(w: StudioWindow, paths) -> None:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
    w.dropEvent(QDropEvent(QPointF(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
    QApplication.processEvents()


class Notice:
    """「BT / 磁力下载须知」: its ``exec`` gives ``answer`` and counts how often it was shown."""

    def __init__(self, monkeypatch, answer=bt_notice.GO):
        self.answer, self.shown, self.texts = answer, 0, []
        notice = self

        def exec_(dlg):
            notice.shown += 1
            notice.texts.append(dlg.text())
            dlg.choice = notice.answer
            return 1 if notice.answer == bt_notice.GO else 0

        monkeypatch.setattr(bt_notice.BtNoticeDialog, "exec", exec_)


class Swarm:
    """Seeding sessions (the production factory, loopback only) and one HTTP tracker on 127.0.0.1; a thread pumps the
    seeders' alerts (each is audited: nothing but 127.0.0.1)."""

    def __init__(self, base: Path):
        self.base = Path(base)
        self.tracker = BL.MiniTracker()
        self.seeders: list = []
        self._lock = threading.Lock()
        self._alive = True
        threading.Thread(target=self._pump, daemon=True, name="e2e-seeders").start()

    def _pump(self) -> None:
        while self._alive:
            with self._lock:
                for s in list(self.seeders):
                    try:
                        s.pump()
                    except Exception:  # noqa: BLE001 - the audit after the test reads what was seen
                        pass
            time.sleep(0.2)

    def torrent(
        self,
        files: dict,
        top: str,
        version: str = "v1",
        piece: int = 256 * 1024,
        up_kb: int = 2048,
        seeds: int = 1,
        seed: int = 1,
    ) -> tuple[bytes, Path]:
        """``files`` ({relative path: size}) below a folder of their own, their .torrent (naming the tracker) and
        ``seeds`` seeders that announced it.  Returns (the .torrent, the folder holding ``top``)."""
        src = BL.payload(self.base / f"src{len(self.seeders)}_{seed}", files, seed=seed)
        data = BL.make_torrent(src, top, version, piece=piece, trackers=[self.tracker.url])
        ih = TM.read_torrent(data).ident
        before = self.tracker.announces[ih]
        with self._lock:
            for _ in range(seeds):
                self.seeders.append(BL.Seeder(data, src, up_kb=up_kb))
        end = time.monotonic() + 20
        while self.tracker.announces[ih] < before + seeds and time.monotonic() < end:
            time.sleep(0.05)
        assert self.tracker.announces[ih] >= before + seeds, "the seeders never announced"
        return data, src

    def magnet(self, data: bytes, name: bool = True) -> str:
        return BL.magnet_of(data, name=name, trackers=[self.tracker.url])

    def close(self) -> None:
        self._alive = False
        with self._lock:
            for s in self.seeders:
                s.close()
        self.tracker.close()


class BtWorld:
    """One offscreen StudioWindow on its own %APPDATA% and download dir; its StudioHost / Scheduler starts real
    ``--worker`` children (``scheduler.worker_command`` as it is, unless a module replaces it).  The swarm, the 须知
    answer, the modal confirmations (recorded, 是), the file list (``files_dialog``) and the Recycle Bin (``bin``)
    are fakes."""

    def __init__(self, og_tmp: Path, appdir: Path, monkeypatch):
        self.tmp, self.appdir, self.mp = Path(og_tmp), Path(appdir), monkeypatch
        self.out = self.tmp / "dl"
        self.out.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
        monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
        monkeypatch.setenv("OG_INTENT_PROBE", "0")
        self.swarm = Swarm(self.tmp / "swarm")
        self.notice = Notice(monkeypatch)
        self.toasts: list[str] = []
        self.asked: list[tuple[str, str]] = []
        self.warned: list[tuple[str, str]] = []
        self.answer = QMessageBox.Yes
        self.bin = self.tmp / "recycle-bin"
        self.trashed: list[str] = []
        self.dialogs: list[dict] = []
        self._choose = None
        self._lines: list[tuple[str, str, str]] = []
        self._lines_lock = threading.Lock()
        self.w: StudioWindow | None = None
        self.first_session = len(bt_session.opened)
        world = self

        def question(parent, title, text, *a, **k):
            world.asked.append((str(title), str(text)))
            return world.answer

        def warning(parent, title, text, *a, **k):
            world.warned.append((str(title), str(text)))
            return QMessageBox.Ok

        def no_modal(*_a, **_k):
            raise AssertionError("a message box opened in an e2e test: it would wait for a click forever")

        def studio_confirm_exec(dlg):
            labels = [lbl.text() for lbl in dlg.findChildren(QLabel) if lbl.text()]
            body = labels[-1] if labels else ""
            world.asked.append((str(dlg.windowTitle()), str(body)))
            res = QDialog.Accepted if world.answer == QMessageBox.Yes else QDialog.Rejected
            dlg.setResult(res)
            return int(res)

        def studio_alert_exec(dlg):
            labels = [lbl.text() for lbl in dlg.findChildren(QLabel) if lbl.text()]
            body = labels[-1] if labels else ""
            world.warned.append((str(dlg.windowTitle()), str(body)))
            dlg.setResult(QDialog.Accepted)
            return int(QDialog.Accepted)

        monkeypatch.setattr(QMessageBox, "question", staticmethod(question))
        monkeypatch.setattr(QMessageBox, "warning", staticmethod(warning))
        monkeypatch.setattr(QMessageBox, "information", staticmethod(warning))
        monkeypatch.setattr(QMessageBox, "exec", no_modal)
        monkeypatch.setattr(WD.StudioConfirmDialog, "exec", studio_confirm_exec)
        monkeypatch.setattr(WD.StudioAlertDialog, "exec", studio_alert_exec)
        monkeypatch.setattr(BF.BtFilesDialog, "exec", lambda dlg: world._files_exec(dlg))
        monkeypatch.setattr(trash, "_shell_recycle", self._recycle)
        monkeypatch.setattr(trash, "recycle_guard", lambda p, size=None, _cache=None: None)

    # ---------------------------------------------------------------- fakes
    def _recycle(self, paths) -> int:
        """The Recycle Bin: every file moves into ``bin`` (nothing is ever deleted)."""
        for p in paths:
            self.bin.mkdir(parents=True, exist_ok=True)
            shutil.move(p, self.bin / f"{len(self.trashed):04d}_{os.path.basename(p)}")
            self.trashed.append(os.path.normcase(os.path.abspath(p)))
        return 0

    def files_dialog(self, choose) -> list[dict]:
        """The real 「选择要下载的文件」 dialog opens; ``choose(dlg)`` ticks files, then 确定.  Returns the record of
        every dialog shown: the listed names, the footer, the choice."""
        self._choose = choose
        return self.dialogs

    def _files_exec(self, dlg) -> int:
        if self._choose is None:
            raise AssertionError("the file list opened but the test expected none")
        self._choose(dlg)
        dlg.update_footer()
        self.dialogs.append({
            "names": sorted(f.name for f in dlg.model.files),
            "footer": dlg.footer.text(),
            "selection": dlg.selection(),
            "ok": dlg.ok.isEnabled(),
            "title": dlg.windowTitle(),
        })
        dlg.setResult(QDialog.Accepted)
        return int(QDialog.Accepted)

    # ---------------------------------------------------------------- the window
    def settings(self, **kw) -> Settings:
        s = Settings.load()
        s.out_dir = str(self.out)
        s.bt_enabled = True
        s.bt_extra_trackers = False
        s.restore_tasks = False
        s.check_updates = False
        s.auto_update_kernel = False
        s.health_probe = False
        s.auto_retry = 0
        s.min_free_gb = 0.0
        s.minimize_to_tray = False
        s.tray_notify = True
        s.watch_clipboard = False
        s.bt_dht = s.bt_lsd = s.bt_upnp = False  # (the loopback rule refuses them)
        s.bt_keep_awake = False
        s.limits = dict(s.limits)
        s.limits["bt"] = 2
        for k, v in kw.items():
            if k == "bt_limit":
                s.limits["bt"] = v
            else:
                setattr(s, k, v)
        s.save()
        return s

    def start(self, **kw) -> StudioWindow:
        w = StudioWindow(self.settings(**kw))
        if w.page_cinema is not None:
            w.page_cinema._init_load_timer.stop()
        w.host.toast_requested.connect(self.toasts.append)
        real = w.sched.on_change

        def spy(st):  # (every task line the scheduler reports, any thread)
            with self._lines_lock:
                self._lines.append((st.id, st.status, st.message))
            real(st)

        w.sched.on_change = spy
        w.switch_workspace("grab", target_page="capture")
        QApplication.processEvents()
        self.w = w
        return w

    def lines(self, st) -> list[str]:
        """The task line texts the scheduler reported for ``st``, oldest first."""
        with self._lines_lock:
            return [m for i, _s, m in self._lines if i == st.id]

    def notice_texts(self) -> list[str]:
        """All StudioHost notifications and toast messages emitted in this session."""
        if self.w is None:
            return list(self.toasts)
        return [n.text for n in self.w.host.notifications] + list(self.toasts)

    def stop(self) -> None:
        w, self.w = self.w, None
        if w is None:
            return
        QApplication.processEvents()
        w.hide()
        w.shutdown()
        w.close()
        w.deleteLater()
        reset_media_focus_for_tests()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QApplication.processEvents()

    def close(self) -> None:
        try:
            self.stop()
        finally:
            self.swarm.close()
        for s in bt_session.opened[self.first_session:]:
            BL.assert_loopback(s)

    # ---------------------------------------------------------------- Studio actions
    def add(self, text: str) -> list:
        """Paste ``text`` into Studio's CapturePage and click 开始下载; returns the newly added tasks."""
        w = self.w
        assert w is not None
        w.switch_page("capture")
        before = set(w.sched.tasks)
        w.page_capture.link_edit.setPlainText(text)
        w.page_capture._refresh_analysis()
        QApplication.processEvents()
        w.page_capture.submit_capture()
        QApplication.processEvents()
        return [t for i, t in list(w.sched.tasks.items()) if i not in before]

    def pick_task_files(self, st, *, ask_all: bool = False, ok_text: str = BF.OK_SAVE) -> bool:
        """Open the real BtFilesDialog for ``st``'s stored torrent/metadata and apply via ``Scheduler.restart``."""
        w = self.w
        assert w is not None
        ident = TM.magnet_ident(st.spec.url)
        bt_opts = st.spec.options.bt if isinstance(getattr(st.spec.options, "bt", None), dict) else {}
        info = BF.torrent_info_of(ident, str(bt_opts.get("torrent") or ""))
        if info is None:
            return False
        progress = BF.file_progress(info, BF.resume_file(ident))
        pick = BF.pick_files(
            w,
            info,
            st.spec.out_dir,
            out_dir=w.s.out_dir,
            selected=bt_opts.get("files"),
            progress=progress,
            reserve=w.s.reserve_gb() * GB,
            ask_all=ask_all,
            ok_text=ok_text,
        )
        if pick is None:
            return False
        if pick.all_next_time:
            w.s.bt_pick_files = False
            w.s.save()
        ok = w.sched.restart(st.id, {"files": pick.files})
        if ok:
            w.notify(f"已按新的选择重新开始「{info.name}」")
        QApplication.processEvents()
        return ok

    def set_bt_dir(self, folder: Path | str) -> None:
        """Navigate Studio ControlCenterPage -> 引擎与 BT, edit BT 目录 and click 保存并应用."""
        w = self.w
        assert w is not None
        w.switch_page("control")
        w.page_control.select_tab("engines")
        w.page_control.bt_dir_edit.setText(str(folder))
        w.page_control.save_settings()
        QApplication.processEvents()

    def pause_tasks(self, tasks: list) -> int:
        w = self.w
        assert w is not None
        w.switch_page("transfers")
        n = sum(1 for st in tasks if w.sched.pause(st.id))
        w.page_transfers.refresh()
        QApplication.processEvents()
        return n

    def resume_tasks(self, tasks: list) -> int:
        w = self.w
        assert w is not None
        w.switch_page("transfers")
        n = sum(1 for st in tasks if w.sched.resume(st.id))
        w.page_transfers.refresh()
        QApplication.processEvents()
        return n

    def remove_tasks(self, tasks: list) -> None:
        """Remove tasks via Studio's TransfersPage / StudioHost (keeping files on disk)."""
        w = self.w
        assert w is not None
        w.switch_page("transfers")
        for st in tasks:
            w.page_transfers._remove_one_task(st)
        QApplication.processEvents()

    def remove_with_data(self, tasks: list) -> bool:
        """Confirm removal, stop running BT workers via StudioHost.remove_tasks, wait for clean worker exit, then
        recycle all task paths through MaintenanceDialog's safe Recycle Bin path."""
        w = self.w
        assert w is not None
        idents = [TM.magnet_ident(st.spec.url) for st in tasks]
        raw_paths = [p for ident in idents if ident for p in bt_storage.task_paths(ident)]
        shown = "\n".join(str(p) for p in raw_paths) or "（还没有下载的数据）"
        if not WD.studio_confirm(
            w,
            "删除任务和已下载的数据",
            f"删除这 {len(tasks)} 个 BT 任务，并把它们已经下载的数据移到回收站吗？\n\n{shown}",
            danger=True,
        ):
            return False
        procs = [st.proc for st in tasks if st.proc is not None]
        w.host.remove_tasks([st.id for st in tasks])
        assert pump(
            lambda: all(p.poll() is not None for p in procs) and w.sched.long_alive() == 0,
            BT_STOP_GRACE + 1.0,
        ), "BT worker did not exit within stop grace"
        safe = MD.safe_bt_paths(
            raw_paths,
            [w.s.bt_root(), *w.s.bt_skip_dirs()],
            keep=[w.s.out_dir, str(app_dir())],
        )
        res = MD.trash_bt_data(safe)
        msg = f"已删除 {len(tasks)} 个 BT 任务：{len(res.get('trashed') or [])} 个文件移到了回收站"
        w.notify(msg, title="BT 任务清理")
        QApplication.processEvents()
        return True

    def maintenance(self) -> MD.MaintenanceDialog:
        assert self.w is not None
        dlg = MD.MaintenanceDialog(self.w.s, lib=None, sched=self.w.sched, parent=self.w)
        assert dlg.wait_idle(20)
        self.mp.setattr(dlg, "_ask", lambda title, text: self.asked.append((title, text)) or True)
        return dlg


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    from cozone.core import scheduler as S

    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    wd = BtWorld(og_tmp, fresh_appdata, monkeypatch)
    yield wd
    wd.close()


def wait_done(st, timeout: float = 120.0) -> None:
    assert pump(lambda: st.status == DONE, timeout), (st.status, st.message, logs(st)[-2500:])


# ====================================================================== T1
def test_t1_a_pasted_magnet_from_the_notice_to_its_folder(world):
    wd = world
    files = {"show/a.mkv": 6 * MB, "show/b.mkv": 6 * MB, "show/c.txt": 3000, "show/sub/d.mkv": 4 * MB}
    data, src = wd.swarm.torrent(files, "show", up_kb=1536)
    info = TM.read_torrent(data)
    names = ["/".join(f.path) for f in info.files]
    assert names == ["show/a.mkv", "show/b.mkv", "show/c.txt", "show/sub/d.mkv"]
    w = wd.start()
    root = Path(w.s.bt_root())
    assert root == wd.out / "bt"
    share_text = f"【资源】{wd.swarm.magnet(data)} 自取"
    w.page_capture.link_edit.setPlainText(share_text)
    QApplication.processEvents()
    w.page_capture._refresh_analysis()
    assert w.page_capture.recog_badge.text() == "1 个链接"
    assert "BT / 磁力" in w.page_capture.recog_lbl.text()
    (st,) = wd.add(share_text)
    assert wd.notice.shown == 1 and w.page_capture.link_edit.toPlainText() == ""
    assert "在日本，下载或上传未经授权的作品违法" in wd.notice.texts[0] and str(root) in wd.notice.texts[0]
    assert st.spec.out_dir == str(root) and st.spec.proxy is None and st.spec.cookies is None
    assert st.spec.options.bt["dht"] is False and st.spec.options.bt["up_kb"] == 1024
    assert cell(w, st, 1) == "磁力" and cell(w, st, 2) == "show"
    assert _human_task_title(st) in ("show", info.ident[:16])
    # the metadata over ut_metadata, stored as a .torrent while the download goes on
    assert pump(lambda: st.status == RUNNING and st.xfer_state == "downloading", 60), (st.status, st.message)
    assert pump(lambda: "已取到种子信息：show · 4 个文件 · 16 MB" in logs(st), 10), logs(st)
    assert TM.torrent_path(info.ident).is_file(), "a magnet's metadata is kept as a .torrent"
    # live transfer state, rates, peers, and Studio OmniBar / Transfers telemetry
    assert pump(lambda: st.xfer_done >= 2 * MB and st.current_speed() > 0, 30), (st.xfer_done, st.xfer_down)
    text = cell(w, st, TMOD.COL_INFO)
    assert re.fullmatch(r"↓\S+/s ↑\S+/s( · [^·]+)*? · 节点 \d+（做种 \d+）", text), text
    assert re.fullmatch(r"\d+(\.\d+)?[KMG]?B/16\.0MB", cell(w, st, TMOD.COL_FILES)), cell(w, st, TMOD.COL_FILES)
    assert 0.0 < st.display_progress() < 1.0 and not TMOD.progress_busy(st)
    w.omnibar.refresh_status()
    assert re.fullmatch(r"↓ \S+/s( · 1 个进行中)?", w.omnibar.speed_btn.text()), w.omnibar.speed_btn.text()
    tip = cell(w, st, TMOD.COL_TARGET, Qt.ToolTipRole)
    assert f"哈希：{info.ident}" in tip and "名称：show" in tip
    # BtFilesDialog on the fetched metadata: two of the four files, Scheduler.restart
    shown = wd.files_dialog(lambda dlg: dlg.model.apply(lambda f: f.name in ("a.mkv", "c.txt")))
    assert wd.pick_task_files(st)
    assert len(shown) == 1 and shown[0]["names"] == ["a.mkv", "b.mkv", "c.txt", "d.mkv"]
    assert shown[0]["selection"] == [0, 2] and shown[0]["footer"].startswith("已选 2 / 4 个文件，6 MB")
    assert st.spec.options.bt["files"] == [0, 2] and TM.load_state(info.ident)["files"] == [0, 2]
    assert any("已按新的选择重新开始「show」" in t for t in wd.notice_texts())
    wait_done(st)
    # DONE: the numbers of the transfer; only the chosen files, byte-identical, no .parts; StudioTransfers row updated
    assert re.fullmatch(r"完成：2 个文件，6 MB（上传 \d+ (MB|KB)）", st.message), st.message
    assert "按新的选择重新开始" in logs(st) and "已按要求停止（重新开始）" in logs(st)
    assert wd.notice.shown == 1, "the notice never shows again (restart, scheduler starts)"
    final = root / "show"
    assert files_below(final) == ["a.mkv", "c.txt"]
    for rel in ("a.mkv", "c.txt"):
        assert BL.digest(final / rel) == BL.digest(src / "show" / rel)
    assert not list(root.rglob("*.parts")) and st.folder == str(final)
    assert BF.display_name(st.message) == st.message and st.progress() == 1.0
    w.page_transfers.refresh()
    assert w.page_transfers.model.rowCount() == 1 and w.page_transfers.model.task_at(0) is st
    assert _human_task_title(st) == "show"
    # the library and 清理 never see the BT folder (the deselected files' partial data is still in .incomplete)
    inc = root / TM.INCOMPLETE_DIR / info.ident[:16]
    left = files_below(inc) if inc.is_dir() else []
    assert set(left) <= {"show/b.mkv", "show/sub/d.mkv"}, left
    assert bool(left) == ("没选的文件已经下载的部分留在了 .incomplete 文件夹里" in logs(st)), logs(st)[-1500:]
    plan = C.scan(w.s.out_dir, app_dir(), bt_dirs=w.s.bt_skip_dirs())
    listed = [str(getattr(i, "path", i)) for c in plan.categories for i in c.items]
    assert not [p for p in listed if os.path.normcase(str(root)) in os.path.normcase(p)], listed
    assert w.library is not None
    w.library.scan(w.s.out_dir, skip=w.s.bt_skip_dirs())
    assert w.library.paths_under(str(root)) == []
    # 维护: what is left of the deselected files, with its finished task; 移到回收站 from there
    if left:
        dlg = wd.maintenance()
        try:
            rows = [(os.path.basename(r["path"]), r["task_id"]) for r in dlg.bt_rows]
            assert rows == [(info.ident[:16], st.id)]
            cells = [dlg.bt_table.item(0, c).text() for c in range(4)]
            assert cells[2:] == ["show", "有任务（完成）"]
            dlg.bt_table.selectRow(0)
            assert dlg.btn_bt_trash.isEnabled()
            assert dlg.trash_bt_selected() == 1
            assert dlg.wait_idle(20) and dlg.wait_idle(20)
            assert not dlg.bt_rows and not (root / TM.INCOMPLETE_DIR).exists()
        finally:
            dlg.close()
            dlg.deleteLater()
        moved = {os.path.relpath(p, os.path.normcase(str(inc))).replace("\\", "/") for p in wd.trashed}
        assert moved == {x.lower() for x in left}, (moved, left)
    assert not (root / TM.INCOMPLETE_DIR).exists()
    assert files_below(final) == ["a.mkv", "c.txt"], "the finished files stay"


# ====================================================================== T2
def test_t2_a_dropped_hybrid_torrent_asks_for_its_files_first(world):
    wd = world
    files = {
        "pack/ep01.mkv": 3 * MB + 5,
        "pack/ep02.mp4": 2 * MB + 7,
        "pack/notes.txt": 1500,
        "pack/cover.jpg": 40000,
    }
    data, src = wd.swarm.torrent(files, "pack", version="hybrid", piece=64 * 1024, up_kb=3072)
    info = TM.read_torrent(data)
    assert any(f.pad for f in info.files), "a hybrid torrent has pad files"
    w = wd.start()
    root = Path(w.s.bt_root())
    incoming = wd.tmp / "incoming"
    incoming.mkdir()
    tfile = incoming / "pack.torrent"
    tfile.write_bytes(data)
    # Pause queue before drop so file selection applies before any piece of deselected files is fetched
    w.host.set_paused(True)
    drop_files(w, [tfile])
    tfile.unlink()  # (the stored copy in %APPDATA%\COZONE\bt\torrents is what the task reads)
    (st,) = bt_tasks(w)
    assert TM.magnet_ident(st.spec.url) == info.ident and "&tr=" not in st.spec.url
    assert BF.stored_torrent_path(info.ident).is_file()
    shown = wd.files_dialog(lambda dlg: dlg.select_videos())
    assert wd.pick_task_files(st, ask_all=True, ok_text=BF.OK_ADD)
    assert len(shown) == 1 and shown[0]["names"] == ["cover.jpg", "ep01.mkv", "ep02.mp4", "notes.txt"]
    want = sorted(i for i, f in enumerate(info.files) if not f.pad and f.path[-1].endswith((".mkv", ".mp4")))
    assert shown[0]["selection"] == want and shown[0]["footer"].startswith("已选 2 / 4 个文件，5 MB")
    assert st.spec.options.bt["files"] == want
    w.host.set_paused(False)
    # the same torrent as a magnet (base32, with its tracker) while it is in the list: 已在队列中
    import base64

    b32 = base64.b32encode(bytes.fromhex(info.btih)).decode()
    again = f"magnet:?xt=urn:btih:{b32}&dn=pack&tr={wd.swarm.tracker.url}"
    assert st.unfinished, "(it is still in the list: queued or downloading)"
    assert wd.add(again) == [] and len(bt_tasks(w)) == 1
    assert wd.notice.shown == 1
    assert any("已在队列中" in t for t in wd.notice_texts()), wd.notice_texts()
    wait_done(st)
    assert re.fullmatch(r"完成：2 个文件，5 MB（上传 \d+ (MB|KB)）", st.message), st.message
    assert files_below(root / "pack") == ["ep01.mkv", "ep02.mp4"]
    for rel in ("ep01.mkv", "ep02.mp4"):
        assert BL.digest(root / "pack" / rel) == BL.digest(src / "pack" / rel)
    assert not (root / TM.INCOMPLETE_DIR).exists() and not list(root.rglob("*.parts"))
    assert wd.notice.shown == 1 and not wd.warned


# ====================================================================== T7
def test_t7_a_started_torrent_keeps_its_folder_a_queued_one_follows_the_new_one(world):
    wd = world
    first, second = wd.tmp / "btA", wd.tmp / "btB"
    data_x, src_x = wd.swarm.torrent({"xx/x.bin": 8 * MB}, "xx", up_kb=1024, seed=3)
    data_y, src_y = wd.swarm.torrent({"yy/y.bin": 2 * MB}, "yy", up_kb=4096, seed=4)
    ix, iy = TM.read_torrent(data_x).ident, TM.read_torrent(data_y).ident
    w = wd.start(bt_dir=str(first), bt_limit=1)
    assert w.s.bt_root() == str(first)
    x, y = wd.add(wd.swarm.magnet(data_x) + "\n" + wd.swarm.magnet(data_y))
    assert {x.spec.out_dir, y.spec.out_dir} == {str(first)}
    assert pump(lambda: x.status == RUNNING and x.xfer_done >= 2 * MB, 60), (x.status, x.message)
    assert y.status == QUEUED, "同时下载的种子数 1"
    assert TM.load_state(ix)["root"] == str(first) and not TM.load_state(iy).get("root")
    # ControlCenterPage → 引擎与 BT → BT 目录 while X downloads (saves settings and refreshes queued specs)
    wd.set_bt_dir(second)
    assert w.s.bt_dir == str(second) and Settings.load().bt_dir == str(second)
    assert y.status == QUEUED and y.spec.out_dir == str(second), "a torrent that never started follows the new folder"
    assert x.status == RUNNING and x.spec.out_dir == str(first)
    # X pauses (its slot goes to Y, which starts in the new folder) and resumes later in its own pinned folder
    assert wd.pause_tasks([x]) == 1
    assert pump(lambda: x.status == PAUSED, 15), (x.status, x.message)
    wait_done(y)
    assert TM.load_state(iy)["root"] == str(second)
    assert wd.resume_tasks([x]) == 1
    wait_done(x)
    assert x.spec.out_dir == str(first) and TM.load_state(ix)["root"] == str(first), "a started one keeps its root"
    assert files_below(first) == ["xx/x.bin"] and files_below(second) == ["yy/y.bin"]
    assert BL.digest(first / "xx" / "x.bin") == BL.digest(src_x / "xx" / "x.bin")
    assert BL.digest(second / "yy" / "y.bin") == BL.digest(src_y / "yy" / "y.bin")
    skip = {os.path.normcase(d) for d in w.s.bt_skip_dirs()}
    assert {os.path.normcase(str(first)), os.path.normcase(str(second))} <= skip

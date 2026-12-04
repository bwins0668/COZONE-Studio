"""v0.14 pre-release review, GUI / wording fixes, offline (offscreen in-process Qt, fake schedulers, no worker).

* ux_docs-1: a BT folder on a drive the download dir is not on: its disk / drive waits and notices say 「BT 保存位置」
  (with the drive), their buttons open / change that folder; the download dir's texts stay as they were.
* ux_docs-2: a YouTube channel subscribed by one tab is widened by its whole-channel link (or told which tab it is);
  another tab of a queued channel says so instead of 「同一链接」; the 类型 cell names the tab.
* ux_docs-3 / -4: the file list's unchecked boxes are visible in the light theme; its two buttons keep their size.
* ux_docs-5 / -6 / -9 / -10 / -11: the BT wording (stall, 做种, 上传不限速, one pair of brackets, the pause tooltip,
  并发上限), a YouTube playlist is 「播放列表」, a lone bad magnet gets the bad-magnet warning, the VPN ban risk.
* ux_docs-7: 维护 → 清理 does not scroll with four 「BT 未完成的数据」 rows.
* known (c): a deep BT folder wraps - the 「BT 下载」 page keeps its default size without scroll bars, the notice its
  width.
* known (e): ``screenshots.py --readme-only`` titles the 设置 → 网络 rows.
* v0.26.2: built-in BT retired - the BT assertions below pin the refusal / read-only legacy behavior
  (scheduler and admission refuse magnets, the BT settings page is gone, legacy records only view / copy).
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtWidgets import QApplication, QScrollArea, QStyle, QStyleOptionViewItem

from cozone.core import scheduler as S
from cozone.core import torrent_meta as TM
from cozone.core.bt_policy import BT_REMOVED_MESSAGE
from cozone.core.errors import UnsupportedError
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.scheduler import FAILED, RUNNING, TaskState
from cozone.core.subscriptions import SubscriptionStore, type_text
from cozone.gui import bt_files_dialog as BF
from cozone.gui import bt_notice
from cozone.gui import mw_input
from cozone.gui import mw_tasks as mwt
from cozone.gui.main_window import MainWindow
from tests import qt_helpers
from tests.test_gui_v014_input import H, close_window, make_settings, multi_torrent, write_torrent
from tests.test_gui_v014_input import no_real_dialogs  # noqa: F401 (autouse: a modal window fails, never blocks)

GB = 1024 ** 3
qt_helpers.silence_message_boxes(mwt)


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: the BT assertions below pin the retirement (gate-closed) behaviour; the default gate is open now."""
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


def _free_drive() -> str:
    for c in "QRSTUVWXYZ":
        if not os.path.exists(f"{c}:\\"):
            return c
    pytest.skip("every drive letter Q-Z exists on this machine")


# ====================================================================== ux_docs-1: a BT folder on another drive
@pytest.fixture
def sched(monkeypatch, fresh_appdata, og_tmp):
    monkeypatch.setattr(S, "spawn_worker", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no worker")))
    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    made = []

    def make():
        s = S.Scheduler(lambda: (6, {"bt": 2}), lambda st: None)
        s.get_reserve_gb = lambda: 2.0
        s.get_out_dir = lambda: str(og_tmp / "dl")
        s._probes.ttl = 0.05
        s.told = []
        s.on_local = lambda what, text: s.told.append((what, text))
        made.append(s)
        return s

    yield make
    for s in made:
        s.shutdown()


def _bt_spec(root: str) -> TaskSpec:
    return TaskSpec(url=f"magnet:?xt=urn:btih:{'c' * 40}&dn=big.iso", platform="bt", kind="single", out_dir=root,
                    options=TaskOptions(bt={"root": root}))


def _wait(s, cond, timeout: float = 8.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        s.poke()
        time.sleep(0.1)
    return cond()


def test_a_full_bt_drive_says_bt_folder_and_its_drive(sched, monkeypatch):
    # v0.26.2: built-in BT retired - admission refuses before any disk probe: a nearly full BT drive no
    # longer produces the old 「BT 保存位置」 disk notice or a task waiting on it.
    q = _free_drive()
    root = f"{q}:\\OmniGrab-BT"
    monkeypatch.setattr(S, "root_available", lambda d: True)
    monkeypatch.setattr(S, "free_space",
                        lambda p: (1 * GB, 32 * GB) if str(p).upper().startswith(q) else (500 * GB, 1000 * GB))
    s = sched()
    with pytest.raises(UnsupportedError) as ei:
        s.add(_bt_spec(root))
    assert str(ei.value) == BT_REMOVED_MESSAGE
    assert not s.tasks and not s.told
    s.poke()
    assert not s.told and "BT 保存位置" not in s.gate_text()


def test_a_bt_drive_that_is_gone_says_bt_folder(sched):
    # v0.26.2: built-in BT retired - a missing BT drive no longer gates a task: admission refuses up front,
    # so there is no root notice and no 「BT 保存位置不可用」 wait in the gate text.
    q = _free_drive()
    root = f"{q}:\\OmniGrab-BT"
    s = sched()
    with pytest.raises(UnsupportedError) as ei:
        s.add(_bt_spec(root))
    assert str(ei.value) == BT_REMOVED_MESSAGE
    assert not s.tasks and not s.told
    s.poke()
    assert not any(w == "root" for w, _ in s.told)
    assert S.BT_ROOT_WAIT not in s.gate_text() and S.ROOT_WAIT not in s.gate_text()
    assert s.local_bt_path("root") == ""


def test_the_download_dir_drive_keeps_its_texts(sched, monkeypatch, og_tmp):
    """(T5 of test_v014_e2e_bt_gate pins the BT folder below the download dir; here a web task's drive gone.)"""
    q = _free_drive()
    s = sched()
    s.get_out_dir = lambda: f"{q}:\\dl"
    st = s.add(TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single",
                        out_dir=f"{q}:\\dl"))
    assert _wait(s, lambda: any(w == "root" for w, _ in s.told)), s.told
    assert ("root", S.ROOT_NOTICE.format(path=f"{q}:\\dl")) in s.told
    assert st.message == S.ROOT_WAIT and s.local_bt_path("root") == ""


class _Host:
    """What ``TasksMixin._on_local_*`` uses of the main window."""

    def __init__(self, bt_path: str):
        self.sched = type("Sched", (), {"local_bt_path": lambda self, what: bt_path})()
        self.notices = type("N", (), {"drop": lambda self, key: None, "retext": lambda self, *a, **k: None})()
        self.notes: list = []
        self.opened: list = []

    def notify(self, text, title="", level="info", tray=False, actions=None, key="", sig="", timeout_ms=0, **_k):
        self.notes.append((title, text, [a for a, _ in actions or []], actions))

    def _update_status(self):
        pass

    def _open_folder(self, folder):
        self.opened.append(("folder", folder))
        return True

    def _open_out_dir(self):
        self.opened.append(("out_dir", ""))

    def _open_settings_tab(self, tab):
        self.opened.append(("settings", tab))

    def _open_settings(self):
        self.opened.append(("settings", "general"))

    def _local_cleanup(self):
        pass

    def _local_go_on(self):
        return 0

    def _local_bt(self, what):
        return mwt.TasksMixin._local_bt(self, what)


def test_the_bt_notices_name_the_bt_folder_and_their_buttons_open_it():
    # v0.26.2: built-in BT retired - legacy BT drive problems are logged only: no notice and no recovery
    # buttons (the old 「打开 BT 保存位置」 / 「修改 BT 保存位置」 actions are gone).
    h = _Host("E:\\OmniGrab-BT")
    mwt.TasksMixin._on_local_problem(h, "disk", "BT 保存位置所在的磁盘（E:）只剩 1 GB…")
    mwt.TasksMixin._on_local_problem(h, "root", S.BT_ROOT_NOTICE.format(path="E:\\OmniGrab-BT"))
    assert h.notes == [] and h.opened == []
    mwt.TasksMixin._on_local_over(h, "root", "back")
    assert h.notes[-1][1] == mwt.BT_LOCAL_BACK["root"]
    # the download dir's: as before
    d = _Host("")
    mwt.TasksMixin._on_local_problem(d, "root", "D:\\dl（…）")
    assert d.notes[-1][0] == "下载目录不可用" and d.notes[-1][2] == ["修改下载目录"]
    mwt.TasksMixin._on_local_problem(d, "disk", "下载目录所在的磁盘…")
    assert d.notes[-1][0] == "磁盘空间不足" and d.notes[-1][2][0] == "打开下载目录"


def test_bt_file_errors_name_the_bt_folder(og_tmp):
    from cozone.engines import bt_storage

    q = _free_drive()
    e = bt_storage.file_error(3, "system", f"{q}:\\OmniGrab-BT\\a.mkv", f"{q}:\\OmniGrab-BT", "file_write")
    assert str(e).startswith(f"BT 保存位置不可用：{q}:\\OmniGrab-BT")


# ====================================================================== ux_docs-2 / -9: YouTube tabs and playlists
def test_a_whole_channel_widens_a_one_tab_subscription(fresh_appdata, og_tmp):
    store = SubscriptionStore(og_tmp / "subs.json")
    sub, created = store.add("https://www.youtube.com/@jawed/videos", "我的频道")
    assert created and sub.url.endswith("/@jawed/videos")
    same, created = store.add("https://www.youtube.com/@jawed")
    assert same is sub and not created and sub.url == "https://www.youtube.com/@jawed" and sub.name == "我的频道"
    assert store.notes == [("widened", "「我的频道」改为订阅整个频道（以前只下视频）")]
    assert len(store) == 1 and SubscriptionStore.load(og_tmp / "subs.json").items[0].url == sub.url


def test_another_tab_of_a_one_tab_subscription_is_told(fresh_appdata, og_tmp):
    store = SubscriptionStore(og_tmp / "subs.json")
    sub, _ = store.add("https://www.youtube.com/@jawed/videos")
    store.add("https://www.youtube.com/@jawed/shorts")
    assert sub.url.endswith("/@jawed/videos")
    assert store.notes == [("section",
                            "「@jawed」已经订阅了（只下视频）：要下整个频道请粘贴频道主页，或右键「修改链接…」")]
    store.notes.clear()
    store.add("https://www.youtube.com/@jawed/videos")
    assert store.notes == [], "the same tab: simply there already"


def test_the_type_cell_names_the_tab_and_the_playlist():
    assert type_text("profile", "youtube", "https://www.youtube.com/@jawed/videos") == "主页（只下视频）"
    assert type_text("profile", "youtube", "https://www.youtube.com/@jawed/shorts") == "主页（只下 Shorts）"
    assert type_text("profile", "youtube", "https://www.youtube.com/@jawed") == "主页"
    assert type_text("collection", "youtube", "https://www.youtube.com/playlist?list=PLBB231211A4F62143") == "播放列表"
    assert type_text("collection", "bilibili", "https://space.bilibili.com/1/lists/2?type=season") == "合集"
    assert type_text("profile", "bilibili", "https://space.bilibili.com/1/upload/opus") == "主页"


def test_rows_of_youtube_playlists_and_tabs(win):
    w = win
    for url, kind in (("https://www.youtube.com/playlist?list=PLBB231211A4F62143", "collection"),
                      ("https://www.youtube.com/@jawed/shorts", "profile")):
        st = w.sched.add(TaskSpec(url=url, platform="youtube", kind=kind, out_dir=w.s.out_dir))
        w.bridge.changed.emit(st)
    QApplication.processEvents()
    cells = sorted(w.model.data(w.model.index(r, 1), Qt.DisplayRole) for r in range(w.model.rowCount()))
    assert cells == sorted(["播放列表", "主页（只下 Shorts）"]), cells


def test_another_tab_of_a_queued_channel_is_no_duplicate_link(win, monkeypatch):
    w = win
    notes = []
    monkeypatch.setattr(w, "notify", lambda text, *a, **k: notes.append(text))
    w.input.setPlainText("https://www.youtube.com/@jawed/videos\nhttps://www.youtube.com/@jawed/shorts")
    w._add_tasks()
    assert [t.spec.url for t in w.sched.tasks.values()] == ["https://www.youtube.com/@jawed/videos"]
    receipt = w._input_controller_obj().receipt
    assert [item.status for item in receipt.items] == ['added', 'busy_other_page']
    assert receipt.items[1].url == 'https://www.youtube.com/@jawed/shorts' and '同账号的另一页面' in receipt.items[1].reason
    assert w.input.toPlainText() == "\nhttps://www.youtube.com/@jawed/shorts", "original separator stays for later"
    notes.clear()
    w.input.setPlainText("https://www.youtube.com/@jawed/videos")
    w._add_tasks()
    receipt = w._input_controller_obj().receipt
    assert receipt.items[0].status == 'already_queued' and receipt.task_ids == tuple(w.sched.tasks)


# ====================================================================== ux_docs-3 / -4: the file list
def _view_ready(dlg, theme: str):
    from cozone.gui import app as gui_app

    gui_app.apply_theme(theme)
    dlg.resize(dlg.sizeHint())
    dlg.show()
    dlg.tree.expandAll()
    QApplication.processEvents()
    return gui_app


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_unchecked_boxes_are_visible_in_both_themes(fresh_appdata, og_tmp, theme):
    from PySide6.QtGui import QColor

    info = TM.read_torrent(multi_torrent(4))
    dlg = BF.BtFilesDialog(info, str(og_tmp / "bt"), out_dir=str(og_tmp), selected=[0, 1],
                           free_space_fn=lambda p: (100 * GB, 500 * GB))
    try:
        gui_app = _view_ready(dlg, theme)
        view = dlg.tree
        img = view.viewport().grab().toImage()
        found = []
        for row in range(dlg.proxy.rowCount(view.rootIndex() if view.rootIndex().isValid() else QModelIndex())):
            idx = dlg.proxy.index(row, 0, QModelIndex())
            for child in [idx] + [dlg.proxy.index(r, 0, idx) for r in range(dlg.proxy.rowCount(idx))]:
                state = child.data(Qt.CheckStateRole)
                if state is None:
                    continue
                opt = QStyleOptionViewItem()
                opt.initFrom(view)
                opt.rect = view.visualRect(child)
                opt.features |= QStyleOptionViewItem.HasCheckIndicator
                rect = view.style().subElementRect(QStyle.SE_ItemViewItemCheckIndicator, opt, view)
                px = [QColor(img.pixel(x, y)) for x in range(rect.left(), rect.right() + 1)
                      for y in range(rect.top(), rect.bottom() + 1)
                      if 0 <= x < img.width() and 0 <= y < img.height()]
                if px:
                    # (the box's edge: the pixel that stands out most from the row - darker in light, lighter in dark)
                    bg = QColor(img.pixel(min(img.width() - 1, opt.rect.right() - 2), rect.center().y()))
                    edge = max(px, key=lambda c: gui_app.contrast(c, bg))
                    found.append((Qt.CheckState(state), gui_app.contrast(edge, bg)))
        unchecked = [c for s, c in found if s == Qt.Unchecked]
        assert unchecked and min(unchecked) >= 3.0, found
        partial = [c for s, c in found if s == Qt.PartiallyChecked]
        assert all(c >= 3.0 for c in partial), found
    finally:
        dlg.close()
        dlg.deleteLater()
        QApplication.instance().setStyleSheet("")


def test_the_save_buttons_keep_their_size(fresh_appdata, og_tmp):
    info = TM.read_torrent(multi_torrent(4))
    dlg = BF.BtFilesDialog(info, str(og_tmp / "bt"), out_dir=str(og_tmp), ask_all=False, ok_text=BF.OK_SAVE,
                           free_space_fn=lambda p: (100 * GB, 500 * GB))
    try:
        dlg.show()
        QApplication.processEvents()
        assert dlg.ok.width() < dlg.width() / 3 and dlg.ok.width() <= dlg.ok.sizeHint().width() * 1.5, (
            dlg.ok.width(), dlg.width())
    finally:
        dlg.close()
        dlg.deleteLater()


# ====================================================================== ux_docs-5 / -6 / -10 / -11: wording
def test_the_stall_setting_says_progress(fresh_appdata, og_tmp):
    # v0.26.2: built-in BT retired - the BT settings editor (and its stall wording) is gone: the legacy
    # value stays stored, and asking for the old 「BT 下载」 tab lands on 常规.
    from PySide6.QtWidgets import QLabel

    from cozone.gui.settings_dialog import TABS, SettingsDialog

    s = make_settings(og_tmp)
    assert s.bt_stall_minutes == 60
    sd = SettingsDialog(s, None, tab="bt")
    try:
        assert "bt" not in TABS and sd.tabs.currentIndex() == TABS["general"]
        texts = [lab.text() for lab in sd.findChildren(QLabel)]
        assert "没有进展时等" not in texts and "一直没有新数据就算失败（0 = 一直等）" not in texts
        assert "没有节点时等" not in texts
    finally:
        sd.deleteLater()


def test_the_engine_says_whether_peers_are_there():
    from cozone.engines import bt_engine as BE

    assert BE.WAITING == "没有可用的节点，继续等待…"
    assert BE.WAITING_SOME.format(peers=12) == "连上 12 个节点，但缺的数据没有人有，继续等待…"


def test_upload_unlimited_and_the_vpn_ban_risk(fresh_appdata, og_tmp):
    s = make_settings(og_tmp, bt_up_kb=0)
    assert "④ 当前设置：上传不限速（下载时，每个种子）" in bt_notice.settings_line(s)
    s.bt_up_kb = 1024
    assert "④ 当前设置：上传限速 1 MB/s（下载时，每个种子）" in bt_notice.settings_line(s)
    assert "很多 VPN / 机场的条款禁止 BT / P2P，可能被封号" in bt_notice.POINTS[1]


def _menu(w, monkeypatch, sel) -> dict:
    class Menu(mwt.QMenu):
        last = None

        def exec(self, *a, **k):
            Menu.last = self

    monkeypatch.setattr(mwt, "QMenu", Menu)
    for st in sel:
        w.bridge.changed.emit(st)
    QApplication.processEvents()
    w._reselect([st.id for st in sel])
    w._context_menu(w.table.viewport().rect().center())
    return {a.text().split("\t")[0]: a for a in Menu.last.actions() if not a.isSeparator()}


def test_the_bt_menu_wording(win, monkeypatch):
    # v0.26.2: built-in BT retired - refresh and admission refuse; only a restored legacy record remains,
    # read-only: its menu views / copies, and mixed selections apply the editable actions to the web rows.
    w = win
    bt = TaskSpec(url=f"magnet:?xt=urn:btih:{H}&dn=x.iso", platform="bt", kind="single", out_dir=w.s.bt_root(),
                  options=TaskOptions(bt={}))
    with pytest.raises(UnsupportedError, match="此版本已移除内置 BT 下载；历史 BT 记录仅供查看。"):
        w._refresh_spec(bt)
    with pytest.raises(UnsupportedError) as ei:
        w.sched.add(bt)
    assert str(ei.value) == BT_REMOVED_MESSAGE
    legacy = TaskState(bt, status=RUNNING)
    w._restore_states([legacy])
    t1 = w.sched.tasks[legacy.id]
    assert t1.status == FAILED and t1.message == BT_REMOVED_MESSAGE and t1.error_reason == "bt_removed"
    t2 = w.sched.add(TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single",
                              out_dir=w.s.out_dir))
    entries = _menu(w, monkeypatch, [t1, t2])
    assert "旧版 BT 记录（只读）" not in entries                     # mixed: the web rows own the menu
    assert mwt.REMOVE_TEXT in entries and "删除任务和已下载的数据" not in " ".join(entries)
    pause = next(a for k, a in entries.items() if k.startswith("⏸ 暂停"))
    assert "（.part）" in pause.toolTip() and "保留续传点" in pause.toolTip()
    only_bt = _menu(w, monkeypatch, [t1])
    assert "旧版 BT 记录（只读）" in only_bt and not only_bt["旧版 BT 记录（只读）"].isEnabled()
    assert "打开文件夹" in only_bt and mwt.ACTION_COPY_MAGNET in only_bt
    assert only_bt["查看下载结果…"].isEnabled() and "复制日志（已脱敏）" in only_bt
    assert not any(k.startswith(("⏸ 暂停", "▶ 继续", "重试", mwt.REMOVE_TEXT)) for k in only_bt)
    w._update_status()
    assert "并发上限 " in w.status_text and "BT 另算" not in w.status_text, w.status_text
    assert "运行中 0" in w.status_text                               # the legacy record no longer counts


def test_a_lone_bad_magnet_gets_the_bad_magnet_warning(win, monkeypatch):
    w = win
    boxes = []
    monkeypatch.setattr(mw_input.QMessageBox, "information", lambda *a, **k: boxes.append(("information",) + a[1:3]))
    monkeypatch.setattr(mw_input.QMessageBox, "warning", lambda *a, **k: boxes.append(("warning",) + a[1:3]))
    w.cb_img.setChecked(False)
    w.cb_vid.setChecked(False)
    w.input.setPlainText("magnet:?xt=urn:btih:xyz&dn=broken")
    w._add_tasks()
    receipt = w._input_controller_obj().receipt
    assert boxes == [] and not w.sched.tasks and len(receipt.items) == 1
    # v0.26.2: built-in BT retired - every magnet is refused with the retirement hint before the old
    # bad-hash warning is ever considered.
    assert receipt.items[0].status == 'refused' and receipt.items[0].reason == mw_input.BT_REMOVED_HINT
    assert w.input.toPlainText() == receipt.items[0].url == 'magnet:?xt=urn:btih:xyz&dn=broken'


def test_a_refused_torrent_is_listed_as_not_added(win, monkeypatch, og_tmp):
    w = win
    boxes = []
    monkeypatch.setattr(mw_input.QMessageBox, "warning", lambda *a, **k: boxes.append(a[1:3]))
    monkeypatch.setattr(w, "_bt_links_ready", lambda links: True)
    monkeypatch.setattr(BF, "layout_names", lambda info, root, ident: ([], "种子里有 30000 个文件，超过 20000 个"))
    path = write_torrent(og_tmp, multi_torrent(3))
    magnet = TM.store_torrent(path)
    w.input.setPlainText(magnet)
    w._add_tasks()
    receipt = w._input_controller_obj().receipt
    assert not boxes and not w.sched.tasks and w.input.toPlainText() == magnet
    assert len(receipt.items) == 1 and receipt.items[0].status == 'refused'
    # v0.26.2: built-in BT retired - the retirement hint replaces the old 30000-file layout refusal; the
    # patched legacy hooks above are never consulted.
    assert receipt.items[0].reason == mw_input.BT_REMOVED_HINT
    assert '种子里有 30000 个文件' not in receipt.items[0].reason


# ====================================================================== ux_docs-7: 维护 with four BT rows
def test_cleanup_does_not_scroll_with_four_bt_rows(win, monkeypatch):
    from cozone.gui import maintenance_dialog as MD

    # (the offscreen screen is small: no cap here, as on a desktop screen - the size is what is checked)
    monkeypatch.setattr(MD.MaintenanceDialog, "_fit_height", lambda self, want: int(want))
    w = win
    for ident in ("1" * 40, "2" * 40, "3" * 40, "4" * 40):
        folder = Path(w.s.bt_root()) / TM.INCOMPLETE_DIR / ident[:16]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "part.bin").write_bytes(b"\0" * 1024)
    md = MD.MaintenanceDialog(w.s, lib=w.library, sched=w.sched, parent=w)
    try:
        md.show()
        md.wait_idle(20)                  # (the scan ends while 存储占用 is shown: the BT box's page is hidden)
        assert md.bt_table.rowCount() == 4
        assert md.height() >= MD.CLEAN_HEIGHT + md.bt_box.sizeHint().height() > MD.BT_HEIGHT, md.height()
        md.tabs.setCurrentIndex(1)
        QApplication.processEvents()
        QApplication.processEvents()    # the measured resize posts the scroll area's final layout
        scrolls = [sc for sc in md.findChildren(QScrollArea) if sc.isVisible() and sc.verticalScrollBar().isVisible()]
        assert not scrolls, (md.width(), md.height(),
                             [(sc.widget().sizeHint().height(), sc.viewport().height(), sc.verticalScrollBar().maximum())
                              for sc in scrolls])
    finally:
        md.close()
        md.deleteLater()


# ====================================================================== known (c): a deep BT folder
def test_a_deep_bt_folder_wraps_and_nothing_scrolls(fresh_appdata, og_tmp):
    # v0.26.2: built-in BT retired - the BT settings page (and its deep-folder wrap note) is gone: asking
    # for it lands on 常规 and no label renders the legacy folder; the notice dialog still wraps it.
    from PySide6.QtWidgets import QLabel

    from cozone.gui.app import plain
    from cozone.gui.settings_dialog import TABS, SettingsDialog

    s = make_settings(og_tmp)
    s.bt_dir = os.path.join(s.out_dir, *(["很深的文件夹_" + "x" * 24] * 6), "OmniGrab-BT")
    assert len(s.bt_dir) > 200
    sd = SettingsDialog(s, None, tab="bt")
    try:
        assert "bt" not in TABS and sd.tabs.currentIndex() == TABS["general"]
        assert not hasattr(sd, "bt_dir_note")
        assert all(s.bt_dir not in plain(lab.text()) for lab in sd.findChildren(QLabel))
    finally:
        sd.close()
        sd.deleteLater()
    nd = bt_notice.BtNoticeDialog(s, None)
    try:
        nd.show()
        QApplication.processEvents()
        assert nd.minimumSizeHint().width() <= 560 and nd.width() <= 560, (nd.minimumSizeHint(), nd.width())
        assert s.bt_dir in nd.text(), "the text itself has no breaks"
    finally:
        nd.close()
        nd.deleteLater()


# ====================================================================== known (e): the index title of 设置 → 网络
def test_readme_only_keeps_the_title_of_the_network_page(run_gui_script, og_tmp):
    """``screenshots.py --readme-only`` renders nothing, so a title the shoot took from the tab is not there: the
    network page needs its own entry (the index rows said 「settings_network」)."""
    out = og_tmp / "shots"
    out.mkdir()
    checks = Path(__file__).resolve().parents[1] / "docs" / "screenshots" / "checks.json"
    (out / "checks.json").write_bytes(checks.read_bytes())
    run_gui_script("screenshots.py", "SCREENSHOTS OK: README rebuilt", "--readme-only", "--out", str(out),
                   "--platform", "offscreen", env_extra={"LOCALAPPDATA": str(og_tmp / "local")})
    text = (out / "README.md").read_text("utf-8")
    assert "| 设置 → 网络<br><code>settings_network.png</code> |" in text
    assert "| 设置 → 网络（对话框默认尺寸）<br><code>settings_network@default.png</code> |" in text

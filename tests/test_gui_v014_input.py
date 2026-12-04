"""v0.14 G3: the link input with YouTube - previews, the clipboard watch, and the retired built-in BT.

* YouTube links (also a bare youtu.be/…) reach the box and the preview names them: 「YouTube·主页」
  「YouTube·单个（链接里的播放列表不下）」…;
* built-in BT download was removed in v0.26.2: magnets (hex / base32 spellings, 【】 in dn), .torrent files dropped
  on the window or opened with the retired Ctrl+O hook, and web .torrent links are all refused with BT_REMOVED_HINT -
  nothing is read or stored, no task is added, no notice or file dialog opens; a browser drop of a magnet
  (text/plain + text/uri-list) still puts one link into the box, where 开始下载 refuses it;
* the retired hooks _import_torrents / _open_torrent_files / _dropped_files return that refusal, the 更多 menu has no
  torrent/BT action and open_torrent_act is gone (the v0.26.2 contract: tests/test_v0262_gui_bt_entries.py);
* the clipboard watch only fills the box (and filters magnets out); the preview is elided at 1000×640 with the
  whole text in its tooltip; a drop without links says 「拖入的内容里没有支持的网页链接」.

Offscreen, in-process Qt (tests/qt_helpers.py), a fresh %APPDATA% per test, no network, no worker ever starts
(the queue is paused, or the download window is closed).
"""
from __future__ import annotations

import base64
import json
import os
import string
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QDate, QEvent, QMimeData, QPointF, QUrl, Qt
from PySide6.QtGui import QDropEvent, QGuiApplication
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from cozone.core import torrent_meta as TM
from cozone.core.bt_policy import BT_REMOVED_MESSAGE
from cozone.core.errors import UnsupportedError
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.scheduler import PAUSED, QUEUED, TaskState
from cozone.core.settings import Settings, tasks_file
from cozone.gui import bt_files_dialog as BF
from cozone.gui import bt_notice
from cozone.gui import main_window as mw
from cozone.gui import mw_input
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: this file pins the retirement (gate-closed) BT behaviour; the default gate is open now."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


H = "c12fe1c06bba254a9dc9f519b335aa7c1367a88a"
B32 = base64.b32encode(bytes.fromhex(H)).decode()
MAGNET = f"magnet:?xt=urn:btih:{H}&dn=ubuntu-24.04.iso"
H2 = "d" * 40
GB = 1024 ** 3


# ====================================================================== helpers (the other v0.14 GUI tests use them)
def torrent_bytes(name: str, files=None, length: int = 0, private: bool = False, piece: int = 4 * 1024 * 1024,
                  trackers=("http://127.0.0.1:9/announce",)) -> bytes:
    """A v1 .torrent written with the contract's bencode: ``files`` = [(path parts, size[, attr])] or one file of
    ``length``."""
    info: dict = {b"name": name.encode("utf-8"), b"piece length": piece}
    total = 0
    if files:
        lst = []
        for f in files:
            parts, size = f[0], f[1]
            d = {b"length": size, b"path": [p.encode("utf-8") for p in parts]}
            if len(f) > 2:
                d[b"attr"] = f[2].encode("ascii")
            lst.append(d)
            total += size
        info[b"files"] = lst
    else:
        info[b"length"] = length
        total = length
    info[b"pieces"] = b"\0" * 20 * max(1, -(-total // piece))
    if private:
        info[b"private"] = 1
    root: dict = {b"info": info}
    if trackers:
        root[b"announce"] = trackers[0].encode()
        root[b"announce-list"] = [[t.encode()] for t in trackers]
    return TM.bencode(root)


def multi_torrent(n: int = 12, total: float = 5.9 * GB, name: str = "合集 [1080p]", private: bool = True):
    size = int(total / (n - 1))
    files = [((f"第{i + 1:02d}话.mkv",), size) for i in range(n - 1)] + [(("说明.txt",), 1000)]
    return torrent_bytes(name, files=files, private=private)


def write_torrent(folder, data: bytes, name: str = "t.torrent"):
    p = folder / name
    p.write_bytes(data)
    return p


def closed_window() -> tuple[str, str]:
    h = time.localtime().tm_hour
    return f"{(h + 2) % 24:02d}:00", f"{(h + 4) % 24:02d}:00"


def make_settings(og_tmp, **kw) -> Settings:
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.health_probe = False
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def flush_deletes() -> None:
    """Run the pending ``deleteLater``s now.  A menu whose actions call Python lambdas, still waiting for its deferred
    delete when the session ends with qt_helpers' ``os._exit``, crashed that exit now and then (0xC0000005 after every
    test passed)."""
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def close_window(w) -> None:
    w.hide()
    for t in ("_health_timer", "_auto_timer", "_daily_timer", "_status_timer", "_save_timer"):
        if getattr(w, t, None) is not None:
            getattr(w, t).stop()
    w._shutdown()  # also ends v019 input/path/receipt workers; retains the production final task save
    flush_deletes()


def _no_modal(what: str):
    def exec_(*_a, **_k):
        raise AssertionError(f"{what} opened in a test: it would wait for a click forever")
    return exec_


@pytest.fixture(autouse=True)
def no_real_dialogs(monkeypatch):
    """The new modal windows fail instead of blocking when a test reaches one it did not replace."""
    monkeypatch.setattr(BF.BtFilesDialog, "exec", _no_modal("选择要下载的文件"))
    monkeypatch.setattr(bt_notice.BtNoticeDialog, "exec", _no_modal("BT / 磁力下载须知"))
    monkeypatch.setattr(QMessageBox, "exec", _no_modal("a message box"))
    yield
    flush_deletes()


class Notice:
    """Replaces the notice dialog's exec: the answer to give and how often it was shown."""

    def __init__(self, monkeypatch, answer=bt_notice.GO):
        self.answer, self.shown, self.texts = answer, 0, []
        notice = self

        def exec_(dlg):
            notice.shown += 1
            notice.texts.append(dlg.text())
            dlg.choice = notice.answer
            return 1 if notice.answer == bt_notice.GO else 0

        monkeypatch.setattr(bt_notice.BtNoticeDialog, "exec", exec_)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def win(app, fresh_appdata, og_tmp):
    w = MainWindow(make_settings(og_tmp))
    w._set_paused(True)                      # never actually download
    yield w
    close_window(w)


@pytest.fixture
def notice(monkeypatch):
    return Notice(monkeypatch)


def _preview(w, text: str) -> str:
    w.input.setPlainText(text)
    QApplication.processEvents()
    w._preview_links()  # typing itself is debounced since v0.18
    return w._preview_full


def _bt_tasks(w) -> list:
    return [t for t in w.sched.tasks.values() if t.spec.platform == "bt"]


# ====================================================================== previews
@pytest.mark.parametrize("link, want", [
    ("https://www.youtube.com/@LinusTechTips", "YouTube·主页"),
    ("https://www.youtube.com/@LinusTechTips/videos", "YouTube·主页（只下视频）"),
    ("https://www.youtube.com/@LinusTechTips/shorts", "YouTube·主页（只下 Shorts）"),
    ("https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw/streams", "YouTube·主页（只下直播回放）"),
    ("youtu.be/dQw4w9WgXcQ", "YouTube·单个"),
    ("https://youtu.be/dQw4w9WgXcQ?si=abcdEFGH1234&t=30", "YouTube·单个"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLBB231211A4F62143&index=3",
     "YouTube·单个（链接里的播放列表不下）"),
    ("https://www.youtube.com/playlist?list=PLBB231211A4F62143", "YouTube·播放列表"),
    ("https://www.youtube.com/@LinusTechTips/community", "YouTube·主页（社区帖子，不支持）"),
    ("https://www.youtube.com/post/UgkxABCDEFG", "YouTube·社区帖子（不支持）"),
    ("https://www.youtube.com/playlist?list=RDdQw4w9WgXcQ", "YouTube·播放列表（自动合辑，不支持）"),
    ("https://www.youtube.com/results?search_query=cats", "YouTube·搜索（不支持）"),
    ("https://x.com/nasa", "X / Twitter·主页"),                        # (the old platforms: as before)
])
def test_youtube_previews(win, link, want):
    assert _preview(win, link) == "识别到：" + want


def test_magnet_previews_and_share_text_with_brackets(win):
    """v0.26.2: the share text's magnet (brackets of dn included) is previewed as the removal refusal, and the box
    no longer takes magnets at all (_append_input keeps only built-in webpage links)."""
    w = win
    share = (f"【资源分享】magnet:?xt=urn:btih:{H}&dn=【字幕组】某动画_第01话（1080p）"
             "&tr=udp://tracker.example:80&tr=http://t2.example/announce&xl=6335076761 大家自取。")
    refused = "识别到：⚠ " + mw_input.BT_REMOVED_HINT
    assert _preview(w, share) == refused
    assert _preview(w, f"magnet:?xt=urn:btih:{B32}") == refused, "the base32 spelling is refused too"
    assert _preview(w, "magnet:?xt=urn:btih:xyz") == "识别到：" + mw_input.BAD_MAGNET_LABEL
    assert mw_input.BAD_MAGNET_LABEL == "磁力·无效的磁力链接（没有有效的哈希）"
    # a magnet is no longer a built-in link: _append_input filters it out, the box stays empty
    assert not mw_input.is_builtin_link(MAGNET)
    w.input.clear()
    assert w._append_input(share) == 0
    assert w.input.toPlainText() == ""
    assert w._append_input(f"magnet:?xt=urn:btih:{B32}&tr=udp://other:1") == 0


def test_web_torrent_links_are_not_downloaded(win, monkeypatch):
    """v0.26.2: a web .torrent link is previewed and refused with the removal hint (WEB_TORRENT_HINT is now that hint)."""
    w = win
    link = "https://releases.example.com/ubuntu-24.04-desktop-amd64.iso.torrent"
    assert _preview(w, link) == "识别到：⚠ " + mw_input.BT_REMOVED_HINT
    assert mw_input.WEB_TORRENT_HINT == mw_input.BT_REMOVED_HINT
    warned = []
    monkeypatch.setattr(mw_input.QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
    w._add_tasks()
    receipt = w._input_controller_obj().receipt
    assert not w.sched.tasks and not warned
    assert len(receipt.items) == 1 and receipt.items[0].status == 'refused'
    assert receipt.items[0].reason == mw_input.BT_REMOVED_HINT and w.input.toPlainText() == link


def test_the_preview_is_elided_at_1000x640_with_the_whole_text_in_its_tooltip(win):
    w = win
    w.show()
    w.resize(1000, 640)
    QApplication.processEvents()
    # (v0.26.2: a magnet's label is now the short removal hint, so the long sample is several webpage links plus a
    # date range - one long summary label that needs eliding, with every link listed in the tooltip)
    links = ["https://x.com/nasa",
             "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
             "https://www.youtube.com/playlist?list=PLBB231211A4F62143",
             "https://www.instagram.com/nasa/",
             "https://www.tiktok.com/@nasa",
             "https://www.bilibili.com/video/BV1xx411c7mD",
             "https://weibo.com/u/1234567890",
             "https://www.threads.net/@nasa",
             "https://www.pinterest.com/nasa/"]
    w.cb_date.setChecked(True)
    w.date_from.setDate(QDate(2020, 1, 1))
    w.date_to.setDate(QDate(2024, 12, 31))
    full = _preview(w, "\n".join(links))
    w._relayout_preview()
    assert len(full) > 80 and full in w.preview.toolTip()
    assert all(link in w.preview.toolTip() for link in links), "the tooltip lists every link"
    assert w.preview.text().endswith("…") and w.preview.text() != full
    fm = w.preview.fontMetrics()
    assert fm.horizontalAdvance(w.preview.text()) <= w.preview.contentsRect().width()


# ====================================================================== .torrent files
def _drop(w, mime: QMimeData) -> None:
    ev = QDropEvent(QPointF(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    w.dropEvent(ev)
    QApplication.processEvents()


def test_dropped_torrents_are_stored_and_previewed(win, og_tmp, fresh_appdata, monkeypatch):
    """v0.26.2: a .torrent drop is refused with the removal hint - no source is read, nothing is stored or previewed
    (the old store-and-preview contract is gone; see tests/test_v0262_gui_bt_entries.py)."""
    w = win
    src = og_tmp / "src"
    src.mkdir()
    single = write_torrent(src, torrent_bytes("ubuntu-24.04.iso", length=int(5.9 * GB)), "single.torrent")
    multi = write_torrent(src, multi_torrent(), "multi.torrent")
    uni = write_torrent(src, torrent_bytes("日本語の名前 ✓", files=[(("a.mkv",), 10), (("b.mkv",), 20)]), "uni.torrent")
    broken = write_torrent(src, b"not a torrent at all", "broken.torrent")

    def forbidden(*a, **k):
        pytest.fail("a removed BT drop read or stored a torrent")

    monkeypatch.setattr(TM, "read_torrent", forbidden)
    monkeypatch.setattr(TM, "store_torrent", forbidden)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(p)) for p in (single, multi, uni, broken)])
    _drop(w, mime)
    assert any(mw_input.BT_REMOVED_HINT in t for t in w.notices.texts()), w.notices.texts()
    assert w.input.toPlainText() == "" and not w.sched.tasks
    assert not (fresh_appdata / "bt").exists(), "nothing is copied to the bt folder"
    # dropped again: still refused, still nothing in the box
    mime2 = QMimeData()
    mime2.setUrls([QUrl.fromLocalFile(str(single))])
    _drop(w, mime2)
    assert w.input.toPlainText() == "" and not _bt_tasks(w)


def test_a_browser_drop_of_a_magnet_gives_one_link(win):
    w = win
    link = f"magnet:?xt=urn:btih:{H.upper()}&dn=%E3%80%90%E5%AD%97%E5%B9%95%E7%BB%84%E3%80%91x&tr=udp%3A%2F%2Ft%3A1"
    mime = QMimeData()
    mime.setText(link)
    mime.setUrls([QUrl(link)])                           # (browsers send text/plain + text/uri-list)
    _drop(w, mime)
    assert len(w.input.toPlainText().splitlines()) == 1
    assert TM.magnet_ident(w.input.toPlainText()) == H


def test_ctrl_o_opens_torrent_files(win, og_tmp, monkeypatch):
    """v0.26.2: 更多 has no 打开种子文件… action and open_torrent_act is gone; the retired Ctrl+O hook refuses without
    a file dialog (the menu contract lives in tests/test_v0262_gui_bt_entries.py)."""
    w = win
    src = og_tmp / "src"
    src.mkdir()
    write_torrent(src, multi_torrent(), "x.torrent")
    assert not hasattr(w, "open_torrent_act")
    w._fill_more_menu()
    assert not any("种子" in a.text() or "BT" in a.text() for a in w.more_menu.actions())

    def forbidden(*a, **k):
        pytest.fail("the retired torrent hook opened a dialog or read a file")

    monkeypatch.setattr(QFileDialog, "getOpenFileNames", staticmethod(forbidden))
    monkeypatch.setattr(TM, "read_torrent", forbidden)
    monkeypatch.setattr(TM, "store_torrent", forbidden)
    assert w._open_torrent_files() == 0
    assert any(mw_input.BT_REMOVED_HINT in t for t in w.notices.texts())
    assert w.input.toPlainText() == "" and not w.sched.tasks


# ====================================================================== 开始下载: BT links are refused
def test_hex_and_base32_spellings_are_one_task(win, notice):
    """v0.26.2: there is no BT task to deduplicate - both spellings are refused and stay in the box, no notice."""
    w = win
    w.input.setPlainText(f"magnet:?xt=urn:btih:{H}\nmagnet:?xt=urn:btih:{B32}&dn=x")
    w._add_tasks()
    QApplication.processEvents()
    assert not _bt_tasks(w) and not w.sched.tasks and notice.shown == 0
    receipt = w._input_controller_obj().receipt
    assert [item.status for item in receipt.items] == ['refused', 'refused']
    assert all(item.reason == mw_input.BT_REMOVED_HINT for item in receipt.items)
    assert receipt.counts == {'refused': 2} and receipt.task_ids == ()
    assert w.input.toPlainText() == f"magnet:?xt=urn:btih:{H}\nmagnet:?xt=urn:btih:{B32}&dn=x"
    assert _preview(w, f"magnet:?xt=urn:btih:{H.upper()}&dn=again") == "识别到：⚠ " + mw_input.BT_REMOVED_HINT
    w._add_tasks()
    assert not _bt_tasks(w) and notice.shown == 0


def test_bt_ignores_images_and_videos_and_needs_its_own_drive(win, notice, monkeypatch):
    """v0.26.2: the magnet is refused whatever the 图片 / 视频 boxes say and no BT drive is ever asked for; the webpage
    link beside it still goes through (the old needs-options / missing-drive / local-wait probes are gone)."""
    w = win
    asked = []
    monkeypatch.setattr(mw_input.QMessageBox, "question", lambda *a, **k: asked.append(a[2]) or mw_input.QMessageBox.No)
    w.cb_img.setChecked(False)
    w.cb_vid.setChecked(False)
    w.input.setPlainText(MAGNET)
    w._add_tasks()
    assert not w.sched.tasks and asked == [], "a magnet alone: refused, no drive question"
    receipt = w._input_controller_obj().receipt
    assert receipt.items[0].status == 'refused' and receipt.items[0].reason == mw_input.BT_REMOVED_HINT
    w.input.setPlainText(f"https://x.com/nasa\nmagnet:?xt=urn:btih:{H2}")
    w._add_tasks()
    assert not _bt_tasks(w) and [t.spec.platform for t in w.sched.tasks.values()] == ["x"]
    assert w.input.toPlainText() == f"\nmagnet:?xt=urn:btih:{H2}", "the web link is consumed; the magnet stays"
    receipt = w._input_controller_obj().receipt
    assert [item.status for item in receipt.items] == ['added', 'refused']
    # a missing BT drive never triggers a question: the magnet is refused before any drive is looked at
    free = [c for c in string.ascii_uppercase[::-1] if not os.path.exists(f"{c}:\\")]
    w.s.bt_dir = f"{free[0]}:\\torrents"
    w.input.setPlainText(f"magnet:?xt=urn:btih:{'e' * 40}")
    w._add_tasks()
    assert not _bt_tasks(w) and asked == [] and notice.shown == 0
    assert w.input.toPlainText() == f"magnet:?xt=urn:btih:{'e' * 40}"


def test_a_multi_file_torrent_asks_for_its_files_first(win, notice, og_tmp, monkeypatch):
    """v0.26.2: _import_torrents refuses every file; the file-list dialog and the picker are never reached, and
    「以后直接全部下载」 is never touched."""
    w = win
    src = og_tmp / "src"
    src.mkdir()
    p = write_torrent(src, multi_torrent())
    p2 = write_torrent(src, multi_torrent(name="另一个合集"), "b.torrent")

    def forbidden(*a, **k):
        pytest.fail("a removed BT import read a torrent or asked for its files")

    monkeypatch.setattr(TM, "read_torrent", forbidden)
    monkeypatch.setattr(TM, "store_torrent", forbidden)
    monkeypatch.setattr(w, "_pick_bt_files", forbidden)
    before = Settings.load().bt_pick_files
    added, dup, errors = w._import_torrents([p, p2])
    assert (added, dup) == (0, 0) and len(errors) == 2
    assert all(mw_input.BT_REMOVED_HINT in e for e in errors)
    assert errors[0].startswith("t.torrent：") and errors[1].startswith("b.torrent：")
    assert w.input.toPlainText() == "" and not w.sched.tasks and notice.shown == 0
    w._add_tasks()
    assert not _bt_tasks(w) and Settings.load().bt_pick_files == before


def test_a_single_file_torrent_never_asks_for_its_files(win, notice, og_tmp, monkeypatch):
    """v0.26.2: a single-file .torrent is refused too - nothing is read, no picker, no task."""
    w = win
    src = og_tmp / "src"
    src.mkdir()
    p = write_torrent(src, torrent_bytes("ubuntu-24.04.iso", length=int(5.9 * GB)))

    def forbidden(*a, **k):
        pytest.fail("a removed BT import read a torrent or asked for its files")

    monkeypatch.setattr(TM, "read_torrent", forbidden)
    monkeypatch.setattr(TM, "store_torrent", forbidden)
    monkeypatch.setattr(w, "_pick_bt_files", forbidden)
    before = Settings.load().bt_pick_files
    added, dup, errors = w._import_torrents([p])
    assert (added, dup, len(errors)) == (0, 0, 1)
    assert mw_input.BT_REMOVED_HINT in errors[0] and errors[0].startswith("t.torrent：")
    assert w.input.toPlainText() == "" and not w.sched.tasks and notice.shown == 0
    assert Settings.load().bt_pick_files == before


def test_a_refused_torrent_layout_is_reported(win, notice, og_tmp, monkeypatch):
    """v0.26.2: no layout is probed any more - the import refuses, and a magnet in the box is refused on commit (the
    old 「文件超过 2 万个」 layout refusal is replaced by the removal hint)."""
    w = win
    src = og_tmp / "src"
    src.mkdir()
    p = write_torrent(src, multi_torrent())

    def forbidden(*a, **k):
        pytest.fail("a removed BT import probed a torrent layout")

    monkeypatch.setattr(TM, "read_torrent", forbidden)
    monkeypatch.setattr(TM, "safe_layout", forbidden)
    added, dup, errors = w._import_torrents([p])
    assert (added, dup) == (0, 0) and mw_input.BT_REMOVED_HINT in errors[0]
    warned = []
    monkeypatch.setattr(mw_input.QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
    w.input.setPlainText(MAGNET)
    w._add_tasks()
    receipt = w._input_controller_obj().receipt
    assert not _bt_tasks(w) and not warned and notice.shown == 0
    assert len(receipt.items) == 1 and receipt.items[0].status == 'refused'
    assert receipt.items[0].reason == mw_input.BT_REMOVED_HINT
    assert w.input.toPlainText() == MAGNET, "the refused magnet stays in the box, unchanged"


def test_a_drop_error_and_the_invalid_magnets_show_hidden_characters_as_marks(win, og_tmp, monkeypatch):
    """v0.26.2: the retired import's refusal names the .torrent as-is (its zero-width characters are no longer marked
    there); the invalid magnet's row in the input experience still shows a direction character as a replacement mark,
    while copy/edit retain the real source."""
    w = win
    src = og_tmp / "src"
    src.mkdir()
    zwsp, wj, rlo = chr(0x200B), chr(0x2060), chr(0x202E)
    p = write_torrent(src, b"not a torrent", f"bad{zwsp}name{wj}.torrent")
    added, dup, errors = w._import_torrents([p])
    assert (added, dup, len(errors)) == (0, 0, 1)
    assert errors[0].startswith(f"bad{zwsp}name{wj}.torrent：") and mw_input.BT_REMOVED_HINT in errors[0]
    warned = []
    monkeypatch.setattr(mw_input.QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
    w.input.setPlainText(f"magnet:?xt=urn:btih:xyz&dn=movie{rlo}4pm.exe")
    w._add_tasks()
    receipt = w._input_controller_obj().receipt
    assert not _bt_tasks(w) and not warned and receipt.items[0].status == 'refused'
    assert receipt.items[0].reason == mw_input.BT_REMOVED_HINT
    shown = w.input_experience.rows.data(w.input_experience.rows.index(0, 0), Qt.DisplayRole)
    assert "dn=movie" + chr(0xFFFD) + "4pm.exe" in shown and rlo not in shown
    assert rlo in receipt.items[0].url and w.input.toPlainText() == receipt.items[0].url, 'copy/edit retain the real source' 


# ====================================================================== the removed 「BT / 磁力下载须知」
def test_the_notice_text_and_cancel_adds_nothing(win, monkeypatch):
    """v0.26.2: the first-run notice is gone - it is never constructed; the magnet is refused directly and the webpage
    link beside it still goes through, nothing is acknowledged."""
    w = win

    def never(*a, **k):
        raise AssertionError("the removed BT notice was constructed")

    monkeypatch.setattr(bt_notice.BtNoticeDialog, "__init__", never)
    w.input.setPlainText(f"https://x.com/nasa\n{MAGNET}")
    w._add_tasks()
    assert not _bt_tasks(w)
    assert [t.spec.platform for t in w.sched.tasks.values()] == ["x"]
    assert w.input.toPlainText() == f"\n{MAGNET}", "the web link is consumed; the refused magnet stays"
    receipt = w._input_controller_obj().receipt
    assert [item.status for item in receipt.items] == ['added', 'refused']
    assert receipt.items[1].reason == mw_input.BT_REMOVED_HINT
    assert Settings.load().bt_notice_ack == 0


def test_the_notice_is_remembered_and_settings_opens_the_bt_page(win, monkeypatch):
    """v0.26.2: nothing is acknowledged, no settings page is opened, and the settings dialog has no BT page (PAGE_KEYS
    is gone; _matrix_modify('bt') is inert)."""
    w = win
    opened = []
    monkeypatch.setattr(w, "_open_settings_tab", lambda tab="general": opened.append(tab))

    def never(*a, **k):
        raise AssertionError("the removed BT notice was constructed")

    monkeypatch.setattr(bt_notice.BtNoticeDialog, "__init__", never)
    w.input.setPlainText(MAGNET)
    w._add_tasks()
    assert opened == [] and not w.sched.tasks
    assert w.s.bt_notice_ack == 0 and Settings.load().bt_notice_ack == 0
    w.input.setPlainText(f"magnet:?xt=urn:btih:{H2}")
    w._add_tasks()
    assert not _bt_tasks(w) and w.s.bt_notice_ack == 0, "never asked, never remembered"
    from cozone.gui import settings_dialog
    assert not hasattr(settings_dialog, "PAGE_KEYS"), "the settings page table is gone"
    assert settings_dialog.SettingsDialog._matrix_modify(SimpleNamespace(), "bt") is None, "the BT page is inert"


def test_a_magnet_queued_already_skips_the_notice(win, notice):
    """v0.26.2: the scheduler refuses a BT spec outright (UnsupportedError); a pasted magnet is refused too - no notice,
    no task, nothing queued."""
    w = win
    with pytest.raises(UnsupportedError, match="未开启"):
        w.sched.add(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=w.s.bt_root(),
                             options=TaskOptions(bt={})))
    assert w.s.bt_notice_ack == 0 and not w.sched.tasks
    w.input.setPlainText(f"magnet:?xt=urn:btih:{B32}&dn=again")
    w._add_tasks()
    assert notice.shown == 0 and not _bt_tasks(w)
    receipt = w._input_controller_obj().receipt
    assert len(receipt.items) == 1 and receipt.items[0].status == 'refused'
    assert receipt.items[0].reason == mw_input.BT_REMOVED_HINT and receipt.task_ids == ()


def test_enter_never_confirms_the_notice(app, fresh_appdata, og_tmp):
    """No button of the notice is a default one: Enter (also on a focused 「我知道了」) does nothing, Esc cancels."""
    from PySide6.QtTest import QTest

    dlg = bt_notice.BtNoticeDialog(make_settings(og_tmp))
    try:
        dlg.show()
        QApplication.processEvents()
        buttons = (dlg.btn_go, dlg.btn_settings, dlg.btn_cancel)
        assert not any(b.isDefault() or b.autoDefault() for b in buttons)
        dlg.btn_go.setFocus()
        QTest.keyClick(dlg.btn_go, Qt.Key_Return)
        QTest.keyClick(dlg, Qt.Key_Enter)
        QApplication.processEvents()
        assert dlg.isVisible() and dlg.choice == bt_notice.CANCEL and dlg.result() == 0
        QTest.keyClick(dlg, Qt.Key_Escape)
        QApplication.processEvents()
        assert not dlg.isVisible() and dlg.choice == bt_notice.CANCEL
    finally:
        dlg.deleteLater()


def _saved_bt_task(out_dir: str, status: str = QUEUED, ident: str = H) -> dict:
    spec = TaskSpec(url=f"magnet:?xt=urn:btih:{ident}&dn=x", platform="bt", kind="single", out_dir=out_dir,
                    options=TaskOptions(bt={"root": os.path.join(out_dir, "bt")}))
    st = TaskState(spec)
    st.status = status
    st.xfer = {"name": "x", "state": "downloading", "done": 1, "total": 10, "uploaded": 0, "files": 1}
    return st.to_dict()


@pytest.mark.parametrize("how", ["tray", "takeover", "visible"])
def test_the_notice_never_shows_on_an_unattended_path(app, fresh_appdata, og_tmp, monkeypatch, how):
    """--tray (autostart), a takeover and a restored list: legacy BT records come back read-only (failed, bt_removed)
    without any window; 继续 / 重试 refuse them and the scheduler's own starts never ask either."""
    def never(*a, **k):
        raise AssertionError("the BT notice opened on an unattended path")

    monkeypatch.setattr(bt_notice.BtNoticeDialog, "__init__", never)
    out = str(og_tmp / "dl")
    tasks_file().write_text(json.dumps([_saved_bt_task(out), _saved_bt_task(out, PAUSED, H2)]), "utf-8")
    start, end = closed_window()
    s = make_settings(og_tmp, restore_tasks=True, window_enabled=True, window_start=start, window_end=end)
    s.save()
    w = MainWindow(s, start_in_tray=how == "tray", resume_restored=how == "takeover")
    try:
        bts = _bt_tasks(w)
        assert len(bts) == 2 and all(t.status == "failed" for t in bts)
        for t in bts:
            assert t.error_reason == "bt_removed" and t.message == BT_REMOVED_MESSAGE
            assert t.spec.out_dir == out and t.proc is None, "the recorded folder and history survive, no worker"
            assert t.xfer["done"] == 1 and t.xfer["total"] == 10
        assert w._resume_tasks(bts) == 0 and w._retry_tasks(bts) == 0
        assert all(t.status == "failed" for t in bts)
        w.sched.poke()
        QApplication.processEvents()
        assert w.s.bt_notice_ack == 0
    finally:
        close_window(w)


# ====================================================================== the clipboard watch
def test_the_clipboard_watch_only_fills_the_box(win):
    w = win
    w.s.watch_clipboard = True
    w._set_paused(False)                                 # (even with the queue running: nothing is added)
    QGuiApplication.clipboard().setText(f"看这个 {MAGNET} 和 youtu.be/dQw4w9WgXcQ")
    w._on_clipboard()
    QApplication.processEvents()
    assert w.input.toPlainText().splitlines() == ["https://youtu.be/dQw4w9WgXcQ"], "the magnet is filtered out"
    assert not w.sched.tasks
    w._set_paused(True)


def test_drop_without_torrents_is_as_before(win):
    w = win
    mime = QMimeData()
    mime.setText("nothing here")
    _drop(w, mime)
    assert w.notices.current == "拖入的内容里没有支持的网页链接"
    mime.setText("https://x.com/nasa")
    _drop(w, mime)
    # (v0.17: a pasted / dropped link ends its line: the next one goes on a line of its own)
    assert w.notices.current == "已添加 1 个网页链接" and w.input.toPlainText() == "https://x.com/nasa\n"

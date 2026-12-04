"""v0.9 大图浏览 (gui/viewer.py), offscreen in-process: pages of a post (natural order, Live Photo pairing), the
scaled / EXIF-aware decode, keyboard navigation (←/→ posts, ↑/↓ PgUp/PgDn files with 「2 / 3」, Home / End,
Enter / Space plays a video or the Live Photo motion part, Esc), 「新」 cleared on show, the actions through the
library dialog (收藏, 编辑标签…, 删除到回收站 through a *fake* recycle bin, 打开所在文件夹, 用系统程序打开),
background preloading, paging past the loaded rows, and that no thread outlives the window.

Nothing opens a real program (``QDesktopServices.openUrl`` and the Explorer launcher are replaced), the real
Recycle Bin is never touched (``core.trash._shell_recycle`` is the moving fake of tests/test_trash.py) and every
temp dir is ``og_tmp`` / ``fresh_appdata``.

v0.11 in-app playback: the v0.9 tests run without it (their videos are fake bytes: the system-player path, which
is also the fallback); the ``player`` tests use real tiny MP4s made by the bundled ffmpeg (imageio-ffmpeg, with an
audio track, muted through ui_state.ini so nothing is heard) and check, offscreen, that QMediaPlayer decodes
frames (``QVideoSink``), that switching pages / closing releases the player and the file, that a Live Photo
plays muted in a loop, and that a file that cannot be decoded falls back to the system-player stand-in.
"""
from __future__ import annotations

import os
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings, QSize, Qt
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import trash as T
from cozone.core.library import Library
from cozone.engines.base import file_exists, write_caption
from cozone.gui import library_dialog as LD
from cozone.gui import qthreads as QT
from cozone.gui import viewer as V
from cozone.gui import viewer_media as VM
from cozone.gui.library_dialog import LibraryDialog
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _system_player_unless_asked(request, monkeypatch):
    """Tests without the ``player`` fixture run as a build without QtMultimedia (the system-player path)."""
    if "player" not in request.fixturenames:
        monkeypatch.setattr(V, "_MM", False)


@pytest.fixture
def player(monkeypatch, fresh_appdata):
    """In-app playback on (QtMultimedia probed afresh), muted through ui_state.ini (no sound in a test run)."""
    monkeypatch.setattr(V, "_MM", None)
    if V.multimedia() is None:
        pytest.skip("this PySide6 has no QtMultimedia")
    st = QSettings(str(fresh_appdata / V.UI_STATE_FILE), QSettings.IniFormat)
    st.setValue("viewer/muted", True)
    st.sync()
    return V.multimedia()


@pytest.fixture
def explorer(monkeypatch):
    """Records what Explorer would have been asked to select (nothing is launched)."""
    calls: list[str] = []
    monkeypatch.setattr(LD, "_launch_explorer", lambda path: calls.append(path))
    return calls


def _image(path: Path, w: int, h: int, color: str, left: str | None = None) -> Path:
    """A JPG / PNG of one colour; ``left``: the left quarter in another colour (orientation checks)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(QColor(color))
    if left:
        p = QPainter(img)
        p.fillRect(0, 0, w // 4, h, QColor(left))
        p.end()
    assert img.save(str(path), "JPG" if path.suffix.lower() == ".jpg" else "PNG", 92)
    return path


def with_exif_orientation(path: Path, orientation: int) -> Path:
    """Insert an APP1 Exif segment carrying only the Orientation tag right after the JPEG's SOI marker
    (Qt's own JPEG writer bakes a transformation into the pixels instead of writing it)."""
    data = path.read_bytes()
    assert data[:2] == b"\xff\xd8"
    tiff = (b"MM" + struct.pack(">HI", 42, 8) + struct.pack(">H", 1) + struct.pack(">HHI", 0x0112, 3, 1)
            + struct.pack(">HH", orientation, 0) + struct.pack(">I", 0))
    payload = b"Exif\x00\x00" + tiff
    path.write_bytes(data[:2] + b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload + data[2:])
    return path


def tree(root: Path) -> Path:
    """W1 (newest): 3 big images named _1 / _2 / _10 (natural order) + caption; W2: a Live Photo pair + a second
    image; W3: a video only (fake bytes, ffmpeg fails -> placeholder); W4 (oldest): an EXIF-rotated photo."""
    dl = root / "dl"
    ig = dl / "instagram" / "nasa"
    for n, c in ((1, "#cc2222"), (2, "#22aa22"), (10, "#2222cc")):
        _image(ig / f"20240104_W1_{n}.jpg", 2400, 1600, c)
    write_caption(ig, "20240104_W1", platform="Instagram", author="@nasa", date="20240104",
                  url="https://www.instagram.com/p/W1/", text="三张大图 the first post")
    wb = dl / "weibo" / "某人"
    _image(wb / "20240103_W2_1.jpg", 400, 300, "#ddcc22")
    (wb / "20240103_W2_1_live.mov").write_bytes(b"m" * 3000)
    _image(wb / "20240103_W2_2.png", 300, 400, "#8822aa")
    write_caption(wb, "20240103_W2", platform="weibo", author="某人", date="20240103",
                  url="https://weibo.com/1/W2", text="实况照片 live photo")
    x = dl / "x" / "elon"
    x.mkdir(parents=True)
    (x / "20240102_W3_1.mp4").write_bytes(b"v" * 5000)
    bl = dl / "bilibili" / "up主"
    with_exif_orientation(_image(bl / "20240101_W4_1.jpg", 400, 200, "#dd2222", left="#2244ee"), 6)
    return dl


@pytest.fixture
def opened(monkeypatch):
    """Records what would have been opened with the system program (nothing is launched)."""
    calls: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", staticmethod(lambda url: calls.append(url.toLocalFile()) or True))
    return calls


def _setup(og_tmp) -> tuple[LibraryDialog, Library, Path]:
    dl = tree(og_tmp)
    lib = Library(og_tmp / "v.db")
    lib.scan(dl)
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.resize(1020, 620)
    dlg.show()
    assert dlg.wait_idle(10)
    assert [r["work_id"] for r in dlg.rows] == ["W1", "W2", "W3", "W4"]
    return dlg, lib, dl


def _open(dlg: LibraryDialog, index: int = 0) -> V.ViewerDialog:
    v = dlg.open_viewer(index)
    assert v is not None and dlg.viewer is v
    v.resize(1000, 700)
    v.activateWindow()
    QApplication.processEvents()
    assert v.decoder.wait_idle(15)
    QApplication.processEvents()
    return v


def _key(v: V.ViewerDialog, key, settle: bool = True) -> None:
    QTest.keyClick(v.canvas, key)
    QApplication.processEvents()
    if settle:
        assert v.decoder.wait_idle(15)
        QApplication.processEvents()


def _pump(cond, timeout=10.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _close(v: V.ViewerDialog) -> None:
    v.close()
    QApplication.processEvents()
    assert v.running_threads == 0
    assert _pump(lambda: QT.orphans() == 0, 15), "a released worker never finished"


def _names(pages) -> list[str]:
    return [os.path.basename(p["path"]) for p in pages]


# ====================================================================== pure helpers
def test_build_pages_natural_order_live_photos_and_kind_filter():
    f = [{"path": rf"D:\d\{name}", "kind": kind, "size": n}
         for n, (name, kind) in enumerate((("a_10.jpg", "image"), ("a_2.jpg", "image"), ("a_1.jpg", "image"),
                                           ("a_1_live.mov", "video"), ("a_3_live.mp4", "video"),
                                           ("a_4.zip", "other")), 1)]
    pages = V.build_pages(f)
    assert _names(pages) == ["a_1.jpg", "a_2.jpg", "a_3_live.mp4", "a_4.zip", "a_10.jpg"]
    assert pages[0]["live"] == r"D:\d\a_1_live.mov", "the motion part rides on its still"
    assert pages[2]["live"] is None and pages[2]["kind"] == "video", "a motion part without its still is a page"
    assert _names(V.build_pages(f, "image")) == ["a_1.jpg", "a_2.jpg", "a_10.jpg"]
    assert V.build_pages(f, "image")[0]["live"] == r"D:\d\a_1_live.mov"
    assert _names(V.build_pages(f, "video")) == ["a_1_live.mov", "a_3_live.mp4"], "類型=视频: the videos themselves"
    assert _names(V.build_pages(f[:3], "video")) == ["a_1.jpg", "a_2.jpg", "a_10.jpg"], "nothing left: show all"
    assert V.build_pages([]) == []
    assert V.natural_key("x_10.jpg") > V.natural_key("x_9.jpg")


def test_read_image_fit_downscales_in_the_decoder_and_applies_exif(og_tmp):
    big = _image(og_tmp / "big.jpg", 4000, 3000, "#336699")
    img, native, shown, err = V.read_image_fit(str(big), QSize(800, 800))
    assert err == "" and not native and shown == QSize(4000, 3000)
    assert img.size() == QSize(800, 600), "decoded straight at the fitting size"
    small = _image(og_tmp / "small.png", 300, 200, "#336699")
    img, native, shown, err = V.read_image_fit(str(small), QSize(800, 800))
    assert native and img.size() == QSize(300, 200), "never enlarged"
    # EXIF orientation 6 (rotate 90° clockwise): a 400x200 landscape file shows as a 200x400 portrait; the blue
    # left quarter ends up at the top
    rot = with_exif_orientation(_image(og_tmp / "rot.jpg", 400, 200, "#dd2222", left="#2244ee"), 6)
    img, native, shown, err = V.read_image_fit(str(rot), QSize(1000, 1000))
    assert shown == QSize(200, 400) and img.size() == QSize(200, 400) and native
    top, bottom = img.pixelColor(100, 20), img.pixelColor(100, 380)
    assert top.blue() > 150 and top.red() < 100 and bottom.red() > 150, (top.name(), bottom.name())
    img, native, shown, err = V.read_image_fit(str(rot), QSize(100, 100))
    assert not native and img.size() == QSize(50, 100), "the scaled size is given in the file's own orientation"
    broken = og_tmp / "broken.jpg"
    broken.write_bytes(b"\xff\xd8 not a jpeg")
    img, native, shown, err = V.read_image_fit(str(broken), QSize(100, 100))
    assert img is None and err


# ====================================================================== navigation + keys
def test_viewer_navigation_keys_counter_and_play(og_tmp, fresh_appdata, opened):
    dlg, lib, dl = _setup(og_tmp)
    try:
        # double-click in the list opens it on that row (the ★ column keeps toggling the star)
        dlg.table.doubleClicked.emit(dlg.table.model().index(0, LD.COL_DATE))
        v = dlg.viewer
        assert v is not None and v.isVisible() and v.row["work_id"] == "W1"
        v.close()
        QApplication.processEvents()
        assert dlg.viewer is None
        v = _open(dlg, 0)
        assert _names(v.pages) == ["20240104_W1_1.jpg", "20240104_W1_2.jpg", "20240104_W1_10.jpg"]
        assert v.canvas.counter == "1 / 3" and v.canvas.image is not None and v.canvas.message == ""
        assert "第 1 / 4 个作品" in v.position.text() and "第 1 / 3 个文件" in v.position.text()
        assert v.title.text() == "nasa" and "Instagram" in v.meta.text() and "2024-01-04" in v.meta.text()
        assert "三张大图" in v.caption.toPlainText() and "instagram.com/p/W1" in v.link.text()
        assert v.canvas.image.width() <= v.canvas.picture_box().width(), "never decoded beyond the window"
        assert "2400×1600" in v.file_info.text()
        _key(v, Qt.Key_Down)
        assert v.p == 1 and v.canvas.counter == "2 / 3"
        _key(v, Qt.Key_PageDown)
        assert v.p == 2 and v.canvas.counter == "3 / 3" and v.canvas.image.pixelColor(10, 10).blue() > 150
        _key(v, Qt.Key_Down)
        assert v.p == 2, "stays on the last file"
        _key(v, Qt.Key_PageUp)
        _key(v, Qt.Key_Up)
        assert v.p == 0 and v.canvas.image.pixelColor(10, 10).red() > 150
        # Enter on a plain picture plays nothing
        _key(v, Qt.Key_Return)
        assert opened == []
        # → : the Live Photo post (2 pages, the motion part is not a page) - Enter / Space play the motion part
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "W2" and _names(v.pages) == ["20240103_W2_1.jpg", "20240103_W2_2.png"]
        assert v.canvas.live and v.canvas.counter == "1 / 2" and v.canvas.hint == V.SYSTEM_LIVE_HINT
        assert v.btn_play.isEnabled() and not v.controls.isVisible(), "no in-app playback: no playback bar"
        _key(v, Qt.Key_Return)
        _key(v, Qt.Key_Space)
        assert [os.path.basename(p) for p in opened] == ["20240103_W2_1_live.mov"] * 2
        _key(v, Qt.Key_Down)
        assert not v.canvas.live and not v.btn_play.isEnabled() and v.canvas.image.width() == 300
        # → : a video (fake file: no frame) shows the ▶ mark; Enter plays it
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "W3" and v.canvas.video and v.canvas.counter == ""
        assert v.canvas.hint == V.SYSTEM_PLAY_HINT and v.player is None
        _key(v, Qt.Key_Enter)
        assert os.path.basename(opened[-1]) == "20240102_W3_1.mp4"
        # → : the EXIF-rotated photo is shown upright (portrait)
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "W4" and v.canvas.image.height() > v.canvas.image.width()
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "W4" and v.status.text() == V.LAST_POST
        _key(v, Qt.Key_Home)
        assert v.row["work_id"] == "W1" and v.p == 0
        _key(v, Qt.Key_Left)
        assert v.row["work_id"] == "W1" and v.status.text() == V.FIRST_POST
        _key(v, Qt.Key_End)
        assert v.row["work_id"] == "W4"
        # the buttons do the same (and Enter on a focused button presses that button)
        v.btn_prev.click()
        assert v.row["work_id"] == "W3"
        v.btn_next.setFocus()
        QTest.keyClick(v.btn_next, Qt.Key_Return)
        QApplication.processEvents()
        assert v.row["work_id"] == "W4" and os.path.basename(opened[-1]) == "20240102_W3_1.mp4", "no play"
        # 用系统程序打开 the current file
        v.btn_open.click()
        assert os.path.basename(opened[-1]) == "20240101_W4_1.jpg"
        # Esc closes; back in the library the post shown last is selected
        QTest.keyClick(v.canvas, Qt.Key_Escape)
        QApplication.processEvents()
        assert not v.isVisible() and dlg.viewer is None
        assert [r["work_id"] for r in dlg.selected()] == ["W4"]
        assert _pump(lambda: QT.orphans() == 0, 15)
        # Enter on the library list opens the viewer on the current row
        dlg.activateWindow()
        QApplication.processEvents()
        dlg.table.setFocus()
        dlg._select_rows([1])
        dlg.table.setCurrentIndex(dlg.table.model().index(1, 0))
        QTest.keyClick(dlg.table, Qt.Key_Return)
        QApplication.processEvents()
        v = dlg.viewer
        assert v is not None and v.row["work_id"] == "W2"
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_viewer_marks_seen_favorite_tags_and_folder(og_tmp, fresh_appdata, opened, explorer, monkeypatch):
    dlg, lib, dl = _setup(og_tmp)
    try:
        ids = {r["work_id"]: r["id"] for r in dlg.rows}
        lib.mark_new([ids["W1"], ids["W2"]], src="instagram:profile:nasa")
        dlg.cb_new.setChecked(True)
        assert _pump(lambda: not dlg._search_timer.isActive() and not dlg.busy and len(dlg.rows) == 2)
        v = _open(dlg, 0)
        assert lib.count_new() == 1, "shown = seen"
        assert dlg.cb_new.text() == "新内容（1）" and dlg.rows[0]["is_new"] == 0
        assert [r["work_id"] for r in dlg.rows] == ["W1", "W2"], "the 新内容 list keeps the row until the next query"
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "W2" and lib.count_new() == 0 and dlg.cb_new.text() == "新内容（0）"
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "W2", "the walk is the 新内容 list it was opened on"
        # F = 收藏 through the dialog (its row shows the star too)
        _key(v, Qt.Key_F)
        assert lib.count(favorite=True) == 1 and v.btn_fav.text() == "★ 已收藏"
        assert next(r for r in dlg.rows if r["work_id"] == "W2")["favorite"] == 1
        _key(v, Qt.Key_F)
        assert lib.count(favorite=True) == 0 and v.btn_fav.text() == "☆ 收藏"
        # 编辑标签… through the dialog's own question
        asked = []
        monkeypatch.setattr(dlg, "_ask_tags", lambda n, common: asked.append((n, common)) or "旅行, 风景")
        v.btn_tags.click()
        assert asked == [(1, [])] and lib.tags_of(ids["W2"]) == ["旅行", "风景"]
        assert v.tags.text() == "标签：旅行、风景"
        # 打开所在文件夹: Explorer with the file shown here selected (v0.11); the second file once on it
        v.btn_folder.click()
        shown = dl / "weibo" / "某人" / "20240103_W2_1.jpg"
        if os.name == "nt":
            assert [os.path.normcase(p) for p in explorer] == [os.path.normcase(str(shown))] and not opened
        else:
            assert os.path.normcase(opened[-1]) == os.path.normcase(str(shown.parent))
        _key(v, Qt.Key_Down)
        v.btn_folder.click()
        if os.name == "nt":
            assert os.path.basename(explorer[-1]) == "20240103_W2_2.png"
        _close(v)
    finally:
        dlg.close()
        lib.close()


class _FakeBin:
    """Moves the files into ``bin_dir`` (stands in for SHFileOperationW; see tests/test_trash.py)."""

    def __init__(self, bin_dir: Path, delay: float = 0.0):
        self.dir = bin_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.calls: list[list[str]] = []
        self.delay = delay

    def __call__(self, paths: list[str]) -> int:
        self.calls.append(list(paths))
        if self.delay:
            time.sleep(self.delay)
        for p in paths:
            os.replace(p, self.dir / f"{len(os.listdir(self.dir))}_{os.path.basename(p)}")
        return 0


def test_viewer_delete_goes_through_the_library_and_the_fake_bin(og_tmp, fresh_appdata, monkeypatch):
    fake = _FakeBin(og_tmp / "fake_bin", delay=0.3)
    monkeypatch.setattr(T, "_shell_recycle", fake)
    monkeypatch.setattr(T, "recycle_guard", lambda path, size=None, _cache=None: None)
    dlg, lib, dl = _setup(og_tmp)
    try:
        asked: list = []
        answer = {"yes": False}
        monkeypatch.setattr(dlg, "_confirm", lambda title, text: asked.append((title, text)) or answer["yes"])
        v = _open(dlg, 1)
        assert v.row["work_id"] == "W2"
        _key(v, Qt.Key_Delete)                                    # declined: nothing happens
        assert len(asked) == 1 and asked[0][0] == "删除到回收站" and "3 个文件" in asked[0][1]
        assert fake.calls == [] and v.row["work_id"] == "W2" and not dlg.op_running
        answer["yes"] = True
        _key(v, Qt.Key_Delete, settle=False)
        assert len(asked) == 2 and dlg.op_running, "the library's own background operation"
        assert v.row["work_id"] == "W3" and v.deleted == [next(r["id"] for r in dlg.rows if r["work_id"] == "W2")]
        assert "第 2 / 3 个作品" in v.position.text()
        _key(v, Qt.Key_Delete, settle=False)                      # while it runs: refused, nothing asked
        assert len(asked) == 2 and v.status.text() == V.BUSY_OP and v.row["work_id"] == "W3"
        assert dlg.wait_op(20) and dlg.wait_idle(10)
        kind, res, err = dlg.last_op
        assert kind == "delete" and err is None and res["posts"] == 1 and res["files"] == 3
        moved = sorted(n.split("_", 1)[1] for n in os.listdir(fake.dir))
        assert moved == ["20240103_W2.txt", "20240103_W2_1.jpg", "20240103_W2_1_live.mov", "20240103_W2_2.png"]
        assert not (dl / "weibo" / "某人" / "20240103_W2_1.jpg").exists() and lib.count() == 3
        wb = dl / "weibo" / "某人"
        assert file_exists(wb / "20240103_W2_1.jpg") and file_exists(wb / "20240103_W2_1_live.mov"), \
            "v0.11: remembered in .og_deleted.txt - an update will not download them again"
        assert [r["work_id"] for r in dlg.rows] == ["W1", "W3", "W4"]
        # the last post: deleting it moves back to the previous one
        _key(v, Qt.Key_End)
        assert v.row["work_id"] == "W4"
        _key(v, Qt.Key_Delete, settle=False)
        assert v.row["work_id"] == "W3"
        assert dlg.wait_op(20) and dlg.wait_idle(10) and lib.count() == 2
        # no recycle bin at all: refused up front, nothing asked
        monkeypatch.setattr(T, "_shell_recycle", None)
        _key(v, Qt.Key_Delete)
        assert len(asked) == 3 and v.status.text() == T.NO_BIN and v.row["work_id"] == "W3"
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_viewer_undecodable_picture_offers_the_system_program(og_tmp, fresh_appdata, opened):
    """A picture Qt cannot decode (corrupt, or a format without a codec such as HEIC) shows why and Enter opens
    it with the system program, like a file type the viewer does not know."""
    dl = og_tmp / "dl"
    bad = dl / "instagram" / "nasa" / "20240101_BAD_1.jpg"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"\xff\xd8 this is no jpeg at all" * 10)
    (dl / "instagram" / "nasa" / "20240101_BAD_2.xyz").write_bytes(b"?" * 50)
    lib = Library(og_tmp / "bad.db")
    lib.scan(dl)
    dlg = LibraryDialog(lib, lambda: str(dl))
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        v = _open(dlg, 0)
        assert v.canvas.image is None and v.canvas.message and v.canvas.hint == V.OPEN_HINT
        assert v.btn_play.isEnabled() and v.canvas.counter == "1 / 2"
        _key(v, Qt.Key_Return)
        assert [os.path.basename(p) for p in opened] == ["20240101_BAD_1.jpg"]
        _key(v, Qt.Key_Down)                                       # an unknown file type
        assert v.canvas.hint == V.OTHER_HINT and v.canvas.message == "20240101_BAD_2.xyz"
        _key(v, Qt.Key_Space)
        assert os.path.basename(opened[-1]) == "20240101_BAD_2.xyz"
        _close(v)
    finally:
        dlg.close()
        lib.close()


# ====================================================================== threads: preloading, paging, lifetime
def test_viewer_preloads_neighbours_so_the_next_picture_is_instant(og_tmp, fresh_appdata):
    dlg, lib, dl = _setup(og_tmp)
    try:
        v = _open(dlg, 0)
        nxt_file, nxt_post = v.pages[1]["path"], v.pages_of(v.rows[1])[0]["path"]
        assert v.decoder.cached(nxt_file) and v.decoder.cached(nxt_post), "neighbours decoded in the background"
        jobs = v.decoder.jobs
        QTest.keyClick(v.canvas, Qt.Key_Down)                     # no event processing: must already be there
        assert v.canvas.image is not None and v.canvas.message == "" and v.canvas.counter == "2 / 3"
        assert v.decoder.wait_idle(15)
        QApplication.processEvents()
        assert v.decoder.cached(v.pages[2]["path"]) and v.decoder.jobs > jobs, "the next one is preloaded again"
        QTest.keyClick(v.canvas, Qt.Key_Right)
        assert v.row["work_id"] == "W2" and v.canvas.image is not None and v.canvas.message == ""
        # a bigger window decodes the current picture again, sharper (once, after the resize settled)
        _key(v, Qt.Key_Left)
        before = v.canvas.image.size()
        v.resize(1500, 1000)
        QApplication.processEvents()
        assert _pump(lambda: v.canvas.image is not None and v.canvas.image.width() > before.width(), 10)
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_viewer_close_while_decoding_never_blocks_or_leaks(og_tmp, fresh_appdata, monkeypatch):
    dlg, lib, dl = _setup(og_tmp)
    gate = threading.Event()
    real = VM.read_image_fit

    def slow(path, target):
        gate.wait(20)
        return real(path, target)

    # v0.43: the decoder lives in gui/viewer_decode.py and late-binds the decode helper at its home
    # (viewer_media), so slow it there rather than on the viewer facade.
    monkeypatch.setattr(VM, "read_image_fit", slow)
    try:
        orphans0 = QT.orphans()
        v = dlg.open_viewer(0)
        QApplication.processEvents()
        worker = v.decoder._worker
        assert worker is not None and worker.isRunning() and worker.parent() is None
        assert v.canvas.message == "正在加载…"
        t0 = time.monotonic()
        QTest.keyClick(v.canvas, Qt.Key_Escape)                   # Esc -> reject -> done -> shutdown
        assert time.monotonic() - t0 < 0.5, "closing must not wait for the decoder"
        QApplication.processEvents()
        assert v.running_threads == 0 and dlg.viewer is None and QT.orphans() == orphans0 + 1
        assert not v._redecode.isActive() and not v._flash_timer.isActive()
        gate.set()
        assert _pump(lambda: QT.orphans() == orphans0, 15), "the released worker ends on its own"
        # the library closing takes an open viewer with it: shut down, closed and deleted while its decode runs
        gate.clear()
        v2 = dlg.open_viewer(1)
        QApplication.processEvents()
        worker2 = v2.decoder._worker
        assert worker2 is not None and worker2.isRunning()
        dlg.close()
        assert v2._shut and v2.running_threads == 0 and dlg.viewer is None and not v2.isVisible()
        QApplication.processEvents()
        import shiboken6

        assert _pump(lambda: not shiboken6.isValid(v2), 5), "deleteLater'd although its worker still runs"
        assert QT.orphans() == orphans0 + 1
        gate.set()
        assert _pump(lambda: QT.orphans() == orphans0, 15)
    finally:
        gate.set()
        dlg.close()
        lib.close()


def test_viewer_pages_past_the_loaded_rows(og_tmp, fresh_appdata):
    """Opened on a dialog that loaded only part of the matches: → at the end fetches the next page (same query,
    keyset paging) in a worker and moves on."""
    dlg, lib, dl = _setup(og_tmp)
    try:
        v = V.ViewerDialog(dlg, dlg.rows[:2], 0, dlg.query(), total=4, parent=dlg)
        v.resize(900, 600)
        v.show()
        QApplication.processEvents()
        assert v.decoder.wait_idle(15)
        assert "第 1 / 4 个作品" in v.position.text()
        _pump(lambda: v._more is None, 10)
        assert len(v.rows) == 4, "within PREFETCH_ROWS of the end: the next page is fetched ahead"
        v.rows[:] = v.rows[:2]                                     # once more, now with the end reached by →
        v.total = 4
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "W2"
        assert _pump(lambda: len(v.rows) == 4 and v._more is None, 10)
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "W3"
        _close(v)
    finally:
        dlg.close()
        lib.close()


# ====================================================================== v0.11 in-app playback (QtMultimedia, offscreen)
def _ffmpeg() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def make_mp4(path: Path, seconds: float = 3.0, size: str = "160x120", audio: bool = True) -> Path:
    """A tiny H.264 MP4 (test pattern, + a 440 Hz AAC track) made by the bundled ffmpeg."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
           f"testsrc=size={size}:rate=15:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast"]
    if audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd += ["-movflags", "+faststart", str(path)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    r = subprocess.run(cmd, capture_output=True, timeout=60, creationflags=flags)
    assert r.returncode == 0 and path.stat().st_size > 1000, r.stderr[-300:]
    return path


def media_tree(root: Path) -> dict[str, Path]:
    """P1 (newest): a picture; V1: a 3 s video with sound; L1: a Live Photo (still + _live.mp4); BAD: garbage."""
    d = root / "dl" / "douyin" / "作者A"
    out = {"dl": root / "dl", "P1": _image(d / "20240107_P1_1.jpg", 320, 240, "#3366aa"),
           "V1": make_mp4(d / "20240106_V1_1.mp4"), "L1": _image(d / "20240105_L1_1.jpg", 160, 120, "#aa6633"),
           "L1live": make_mp4(d / "20240105_L1_1_live.mp4", seconds=1.5, audio=True)}
    bad = d / "20240104_BAD_1.mp4"
    bad.write_bytes(b"\x00\x01 this is not a video " * 400)
    out["BAD"] = bad
    return out


def _media_setup(og_tmp) -> tuple[LibraryDialog, Library, dict]:
    m = media_tree(og_tmp)
    lib = Library(og_tmp / "media.db")
    lib.scan(m["dl"])
    dlg = LibraryDialog(lib, lambda: str(m["dl"]))
    dlg.resize(1020, 620)
    dlg.show()
    assert dlg.wait_idle(10)
    assert [r["work_id"] for r in dlg.rows] == ["P1", "V1", "L1", "BAD"]
    return dlg, lib, m


def _deleted_later(obj) -> bool:
    import shiboken6

    for _ in range(50):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 52)            # QEvent.DeferredDelete
        if not shiboken6.isValid(obj):
            return True
        time.sleep(0.02)
    return not shiboken6.isValid(obj)


def test_inapp_player_decodes_frames_switches_and_releases(og_tmp, player, opened):
    dlg, lib, m = _media_setup(og_tmp)
    try:
        v = _open(dlg, 1)
        assert v.row["work_id"] == "V1" and v.controls.isVisible() and v.canvas.hint == V.PLAY_HINT
        assert _pump(lambda: v.player is not None and v.player.frames >= 3, 20), "QVideoSink got decoded frames"
        p = v.player
        assert os.path.normcase(v.media_path) == os.path.normcase(str(m["V1"]))
        assert v.media_stack.currentWidget() is p.video, "the video replaced the still once frames came"
        assert p.audio.isMuted() and v.controls.btn_mute.isChecked(), "静音 remembered from ui_state.ini"
        assert p.player.loops() == -1 and v.controls.btn_loop.isChecked(), "循环 is on by default"
        assert _pump(lambda: p.player.duration() > 2500 and v.controls.slider.maximum() == p.player.duration(), 10)
        assert v.controls.time.text().endswith(" / 0:03") and not v.controls.live.isVisible()
        assert opened == [], "nothing went to the system player"
        # Space / Enter: pause and play on (the window keeps the keys; ←/→ still switch posts)
        _key(v, Qt.Key_Space, settle=False)
        assert _pump(lambda: not p.playing, 5) and v.controls.btn_play.text() == "▶"
        v._seek_to(500)                                       # the seek bar
        assert _pump(lambda: abs(p.player.position() - 500) < 300, 5), p.player.position()
        v.seek_by(1000)                                       # Shift+→ (SEEK_STEP_MS)
        assert _pump(lambda: abs(p.player.position() - 1500) < 300, 5), p.player.position()
        # 循环 / 静音 switches apply at once and are remembered (toggled while paused: nothing is heard)
        v.controls.btn_loop.click()
        assert p.player.loops() == 1 and not v._loop
        QTest.keyClick(v.canvas, Qt.Key_M)
        assert not p.audio.isMuted() and not v.controls.btn_mute.isChecked()
        st = V.ViewerDialog._ui_settings()
        assert st.value("viewer/loop") in (False, "false") and st.value("viewer/muted") in (False, "false")
        QTest.keyClick(v.canvas, Qt.Key_M)
        assert p.audio.isMuted() and V.ViewerDialog._media_prefs() == (True, False)
        _key(v, Qt.Key_Return, settle=False)
        assert _pump(lambda: p.playing, 5) and v.controls.btn_play.text() == "⏸"
        # → the Live Photo: its motion part plays muted in a loop, whatever the switches say
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "L1" and v.canvas.live and v.canvas.hint == V.LIVE_HINT
        assert _pump(lambda: v.media_path.endswith("_live.mp4") and p.frames >= 2, 20)
        assert p.audio.isMuted() and p.player.loops() == -1 and v.controls.live.isVisible()
        assert not v.controls.slider.isVisible() and not v.controls.btn_mute.isVisible()
        # → back to the top (a picture): the player stops and lets go of the file
        _key(v, Qt.Key_Home)
        assert v.row["work_id"] == "P1" and v.media_path == "" and p.player.source().isEmpty()
        assert not p.playing and v.media_stack.currentWidget() is v.canvas and not v.controls.isVisible()
        moved = m["L1live"].with_name("moved.mp4")
        os.replace(m["L1live"], moved)                      # not held open any more
        os.replace(moved, m["L1live"])
        # fast ←/→ over a video starts nothing until the user stops on it
        v.show_post(1)
        v.show_post(0)
        assert v._pending is None and v.media_path == "" and not v._play_timer.isActive()
        qp = p.player
        _close(v)
        assert v.player is None and _deleted_later(qp), "closing deletes the player"
    finally:
        dlg.close()
        lib.close()


def test_a_mouse_click_on_a_side_button_leaves_space_and_enter_to_the_video(og_tmp, player, opened):
    """A click on 「☆ 收藏」 (or 下一个 / 用系统程序打开 / 删除…) must not keep the keys: Space / Enter pause and play
    the video, they no longer click that button again (it took the focus).  The side panel's 「▶ 播放」 follows the
    state, and the bar's 静音 / 循环 say when they are on (the checked shade alone is hardly visible)."""
    dlg, lib, m = _media_setup(og_tmp)
    try:
        v = _open(dlg, 1)
        assert _pump(lambda: v.player is not None and v.player.playing and v.player.frames >= 2, 20)
        p = v.player
        assert v.btn_play.text() == "⏸ 暂停"
        # the video widget embeds a native window: it must not keep the keyboard focus (the hidden canvas handed it
        # on; a click on the picture activates it) -- keys sent there never reach this dialog on a real desktop
        assert QApplication.focusWindow() is v.windowHandle()
        tops = [t.windowHandle() for t in QApplication.topLevelWidgets()]
        for w in QGuiApplication.allWindows():
            if w.isVisible() and not any(w is t for t in tops):
                w.requestActivate()                      # what a click on the video picture does
        assert _pump(lambda: QApplication.focusWindow() is v.windowHandle(), 5)
        QTest.mouseClick(v.btn_fav, Qt.LeftButton)
        faved = v.btn_fav.text()
        assert faved.startswith("★") and QApplication.focusWidget() is not v.btn_fav
        assert all(b.focusPolicy() == Qt.TabFocus for b in (v.btn_fav, v.btn_next, v.btn_open, v.btn_delete))
        QTest.keyClick(QApplication.focusWidget() or v, Qt.Key_Space)
        assert _pump(lambda: not p.playing, 5) and v.btn_fav.text() == faved, "Space paused; 收藏 is untouched"
        assert v.btn_play.text() == "▶ 播放"
        QTest.keyClick(QApplication.focusWidget() or v, Qt.Key_Return)
        assert _pump(lambda: p.playing, 5) and v.btn_fav.text() == faved
        # 静音 is remembered on (ui_state.ini), 循环 on by default: both say so; switched off, the mark goes
        assert (v.controls.btn_mute.text(), v.controls.btn_loop.text()) == ("✓ 静音", "✓ 循环")
        v.controls.btn_loop.click()
        QTest.keyClick(v.canvas, Qt.Key_M)
        assert (v.controls.btn_mute.text(), v.controls.btn_loop.text()) == ("静音", "循环")
        assert v.controls.btn_mute.objectName() == "mediaSwitch"
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_inapp_player_failure_shows_why_and_falls_back_to_the_system_player(og_tmp, player, opened):
    dlg, lib, m = _media_setup(og_tmp)
    bad = str(m["BAD"])
    try:
        v = _open(dlg, 3)
        assert v.row["work_id"] == "BAD"
        assert _pump(lambda: bad in v.media_failed, 20), "the player reported the broken file"
        assert v.media_path == "" and not v.controls.isVisible() and v.media_stack.currentWidget() is v.canvas
        assert v.canvas.message.startswith("程序内无法播放：") and v.canvas.hint == V.FAILED_HINT
        assert opened == [] and v.fallbacks == [], "a failed autoplay never launches anything by itself"
        _key(v, Qt.Key_Return)
        assert [os.path.normcase(p) for p in opened] == [os.path.normcase(bad)], "Enter: the system player"
        # a play asked for (Space before the autoplay timer) that fails goes on in the system player at once
        v.media_failed.clear()
        v.show_post(2)
        v.show_post(3)
        assert v._pending and v._pending[0] == bad
        assert v.play()
        assert _pump(lambda: v.fallbacks == [bad], 20)
        assert len(opened) == 2 and v.status.text() == V.FALLBACK_FLASH
        # the good video next to it still plays in the window
        _key(v, Qt.Key_Home)
        v.show_post(1)
        assert _pump(lambda: v.player.frames >= 2 and v.media_path.endswith("V1_1.mp4"), 20)
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_inapp_player_lets_go_of_the_file_before_a_delete(og_tmp, player, monkeypatch):
    fake = _FakeBin(og_tmp / "fake_bin")
    monkeypatch.setattr(T, "_shell_recycle", fake)
    monkeypatch.setattr(T, "recycle_guard", lambda path, size=None, _cache=None: None)
    dlg, lib, m = _media_setup(og_tmp)
    try:
        monkeypatch.setattr(dlg, "_confirm", lambda title, text: True)
        v = _open(dlg, 1)
        assert _pump(lambda: v.player is not None and v.player.frames >= 2, 20)
        assert os.path.normcase(v.media_path) == os.path.normcase(str(m["V1"]))   # held open (locked on Windows)
        _key(v, Qt.Key_Delete, settle=False)
        assert dlg.wait_op(20) and dlg.wait_idle(10)
        kind, res, err = dlg.last_op
        assert err is None and res["files"] == 1 and res["failed"] == [], res
        assert "20240106_V1_1.mp4" in [n.split("_", 1)[1] for n in os.listdir(fake.dir)]
        assert file_exists(m["V1"]), "remembered: an update will not fetch it again"
        assert v.row["work_id"] == "L1"
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_inapp_player_without_a_backend_plays_in_the_system_player_at_once(og_tmp, player, opened, monkeypatch):
    """QtMultimedia imports but has no usable backend (a broken package): Enter pressed before the autoplay timer
    went off opens the system player at once - not only on a second press - and in-app playback stays off."""
    monkeypatch.setattr(V, "PLAY_DELAY_MS", 600_000)                 # the autoplay timer never fires here
    monkeypatch.setattr(V._Player, "available", property(lambda self: False))
    dlg, lib, m = _media_setup(og_tmp)
    try:
        v = _open(dlg, 1)
        assert v.row["work_id"] == "V1" and v._pending and v.player is None and opened == []
        _key(v, Qt.Key_Return, settle=False)
        assert [os.path.normcase(p) for p in opened] == [os.path.normcase(str(m["V1"]))]
        assert v.player is None and V.multimedia() is None and not v.controls.isVisible()
        assert v.canvas.hint == V.SYSTEM_PLAY_HINT and v.fallbacks == []
        _key(v, Qt.Key_Return, settle=False)                           # the usual system-player path from now on
        assert len(opened) == 2
        _close(v)
    finally:
        dlg.close()
        lib.close()


# ====================================================================== v0.13: 原尺寸 / 全屏 / 滚轮 / 幻灯片
def big_tree(root: Path) -> dict[str, Path]:
    """B1 (newest): a 4096x3072 JPEG with EXIF orientation 6 (shown 3072x4096, the size of a 小红书 original), the
    left quarter blue (it ends up at the top); B2: a second big picture; B3: a small one (fits the window); B4: a video
    (fake bytes)."""
    d = root / "dl" / "xiaohongshu" / "作者"
    out = {"dl": root / "dl"}
    out["B1"] = with_exif_orientation(_image(d / "20240104_B1_1.jpg", 4096, 3072, "#cc3333", left="#2244ee"), 6)
    out["B2"] = _image(d / "20240103_B2_1.jpg", 3000, 2000, "#33aa33")
    out["B3"] = _image(d / "20240102_B3_1.png", 300, 200, "#8888ee")
    (d / "20240101_B4_1.mp4").write_bytes(b"v" * 5000)
    return out


def _big_setup(og_tmp) -> tuple[LibraryDialog, Library, dict]:
    m = big_tree(og_tmp)
    lib = Library(og_tmp / "big.db")
    lib.scan(m["dl"])
    dlg = LibraryDialog(lib, lambda: str(m["dl"]))
    dlg.resize(1020, 620)
    dlg.show()
    assert dlg.wait_idle(10)
    assert [r["work_id"] for r in dlg.rows] == ["B1", "B2", "B3", "B4"]
    return dlg, lib, m


def _wheel(widget, dy: int, pos=None) -> None:
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent

    p = QPointF(pos if pos is not None else widget.rect().center())
    e = QWheelEvent(p, QPointF(widget.mapToGlobal(p.toPoint())), QPoint(0, 0), QPoint(0, dy), Qt.NoButton,
                    Qt.NoModifier, Qt.NoScrollPhase, False)
    QApplication.sendEvent(widget, e)
    QApplication.processEvents()


def test_fullscreen_hides_the_panel_and_esc_leaves_it_before_closing(og_tmp, fresh_appdata):
    dlg, lib, m = _big_setup(og_tmp)
    try:
        v = _open(dlg, 2)
        geo = v.geometry()
        assert v.panel.isVisible() and not v.isFullScreen()
        _key(v, Qt.Key_F11)
        assert _pump(lambda: v.isFullScreen(), 5) and not v.panel.isVisible()
        assert v._lay.contentsMargins().left() == 0 and v.canvas.toast == V.FULL_HINT, "the panel's flash is hidden"
        _key(v, Qt.Key_F)                                          # the keys work as before
        assert lib.count(favorite=True) == 1 and v.btn_fav.text() == "★ 已收藏"
        _key(v, Qt.Key_Escape)
        assert _pump(lambda: not v.isFullScreen(), 5) and v.isVisible() and dlg.viewer is v, "Esc left fullscreen only"
        assert v.panel.isVisible() and v._lay.contentsMargins().left() == 8 and v.canvas.toast == ""
        assert _pump(lambda: v.geometry() == geo, 5), (v.geometry(), geo)
        _key(v, Qt.Key_F11)
        assert _pump(lambda: v.isFullScreen(), 5)
        _key(v, Qt.Key_F11)                                        # F11 again leaves it too
        assert _pump(lambda: not v.isFullScreen(), 5) and v.panel.isVisible()
        _key(v, Qt.Key_F11)
        assert _pump(lambda: v.isFullScreen(), 5) and not v.panel.isVisible()
        v.showNormal()                                             # left by the system (Win+↓): the panel comes back
        assert _pump(lambda: not v.isFullScreen() and v.panel.isVisible(), 5)
        assert v._lay.contentsMargins().left() == 8
        _key(v, Qt.Key_F11)
        assert _pump(lambda: v.isFullScreen(), 5)
        before = bytes(v._normal_geo)
        v.close()                                                  # closed in fullscreen: the size before is kept
        QApplication.processEvents()
        assert bytes(V.ViewerDialog._ui_settings().value("viewer/geometry")) == before
        assert v.running_threads == 0
    finally:
        dlg.close()
        lib.close()


def test_zoom_to_original_size_pans_and_zooms_around_the_cursor(og_tmp, fresh_appdata):
    """E6: a 3072x4096 original was only ever shown at 570x760.  Z / a double-click shows it 1:1 (EXIF orientation
    applied), a drag pans without passing its edges, the wheel zooms around the cursor; back at the fitted size
    the full-size picture is let go."""
    from PySide6.QtCore import QPoint, QRectF

    dlg, lib, m = _big_setup(og_tmp)
    try:
        v = _open(dlg, 0)
        c = v.canvas
        assert v.canvas.image.width() < 3072 and not v.zoomed
        assert "3072×4096" in v.file_info.text(), "the size as shown (EXIF orientation 6: portrait)"
        _key(v, Qt.Key_Z)
        assert v.zoomed and c.zoom == 1.0 and c.shown.width() == 3072 and c.shown.height() == 4096
        assert _pump(lambda: v.full_image is not None, 15) and v.full_jobs == 1
        full = v.full_image
        assert (full.width(), full.height()) == (3072, 4096)
        assert full.pixelColor(1500, 40).blue() > 150 and full.pixelColor(1500, 4050).red() > 150, "upright"
        assert c.pannable() and c.cursor().shape() == Qt.OpenHandCursor
        # 1:1: the view shows exactly its own size in picture pixels, from the middle
        vr = c.view_in_picture()
        dpr = c._dpr()
        assert abs(vr.width() - c.contentsRect().width() * dpr) < 1.5 and abs(vr.center().x() - 1536) < 1.5
        # pan: never past the edges
        c.pan(100000, 100000)
        assert c.view_in_picture().topLeft() == QRectF(0, 0, 1, 1).topLeft()
        c.pan(-100000, -100000)
        br = c.view_in_picture().bottomRight()
        assert abs(br.x() - 3072) < 0.01 and abs(br.y() - 4096) < 0.01
        # a mouse drag moves the picture with the pointer
        before = QRectF(c.view_in_picture())
        QTest.mousePress(c, Qt.LeftButton, Qt.NoModifier, QPoint(500, 300))
        QTest.mouseMove(c, QPoint(560, 340))
        QTest.mouseRelease(c, Qt.LeftButton, Qt.NoModifier, QPoint(560, 340))
        after = c.view_in_picture()
        assert abs((before.x() - after.x()) - 60 * dpr) < 1.5 and abs((before.y() - after.y()) - 40 * dpr) < 1.5
        # the wheel zooms around the cursor: the picture point under it stays under it
        at = QPoint(300, 200)
        p0 = c.picture_point(at)
        _wheel(c, 120, at)
        assert abs(c.zoom - V.ZOOM_STEP) < 1e-6 and v.row["work_id"] == "B1", "zoomed, no post switch"
        p1 = c.picture_point(at)
        assert abs(p0.x() - p1.x()) < 1.0 and abs(p0.y() - p1.y()) < 1.0
        for _ in range(40):
            _wheel(c, 120, at)
        assert c.zoom == V.MAX_ZOOM
        for _ in range(60):                                        # down to the fitted size: back to fit
            _wheel(c, -120, at)
            if not v.zoomed:
                break
        assert not v.zoomed and v.full_image is None and c.full is None and v.row["work_id"] == "B1"
        # a double-click toggles too, around the clicked point
        QTest.mouseDClick(c, Qt.LeftButton, Qt.NoModifier, QPoint(200, 150))
        assert v.zoomed and c.zoom == 1.0
        QTest.mouseDClick(c, Qt.LeftButton, Qt.NoModifier, QPoint(200, 150))
        assert not v.zoomed
        # a small picture (fits): 1:1 is its fitted size, nothing extra is decoded
        _key(v, Qt.Key_Right)
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "B3"
        jobs = v.full_jobs
        _key(v, Qt.Key_Z)
        assert v.zoomed and c.zoom == 1.0 and not c.pannable() and v.full_jobs == jobs and c.full is c.image
        # a video page: no zoom
        _key(v, Qt.Key_Right)
        assert v.row["work_id"] == "B4" and not v.zoomed
        _key(v, Qt.Key_Z)
        assert not v.zoomed and v.status.text() == V.ZOOM_ONLY_PICTURES
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_only_one_full_size_picture_is_held_and_released_on_the_next_post(og_tmp, fresh_appdata, monkeypatch):
    """E6: 152 ms / 50 MB per full-size decode.  One at a time, the one of the page shown; ←/→ lets it go; closing
    while one decodes never blocks and leaves no thread behind."""
    gate = threading.Event()
    calls: list[str] = []
    real = V.read_image_full

    def slow(path):
        calls.append(os.path.basename(path))
        gate.wait(20)
        return real(path)

    monkeypatch.setattr(V, "read_image_full", slow)
    dlg, lib, m = _big_setup(og_tmp)
    try:
        v = _open(dlg, 0)
        orphans0 = QT.orphans()
        _key(v, Qt.Key_Z)
        assert v.zoomed and v._full_worker is not None and calls == ["20240104_B1_1.jpg"]
        _key(v, Qt.Key_Right)                                      # B2 while B1 still decodes
        assert not v.zoomed and v._full_want is None
        _key(v, Qt.Key_Z)
        assert v.zoomed and v._full_want == str(m["B2"]) and v.full_jobs == 1, "it waits for the running one"
        gate.set()
        assert _pump(lambda: v.full_image is not None, 15)
        assert calls == ["20240104_B1_1.jpg", "20240103_B2_1.jpg"] and v._full[0] == str(m["B2"])
        assert (v.full_image.width(), v.full_image.height()) == (3000, 2000)
        _key(v, Qt.Key_Left)
        assert v.full_image is None and v.canvas.full is None and not v.zoomed
        assert all(e[0] is None or e[0].width() * e[0].height() < 2_000_000 for e in v.decoder._cache.values()), \
            "the fitted cache never holds a full-size picture"
        # closing while a full-size decode runs
        gate.clear()
        _key(v, Qt.Key_Z)
        assert v._full_worker is not None
        t0 = time.monotonic()
        QTest.keyClick(v.canvas, Qt.Key_Escape)
        assert time.monotonic() - t0 < 0.5 and v.running_threads == 0 and dlg.viewer is None
        gate.set()
        assert _pump(lambda: QT.orphans() == orphans0, 15), "the released decode ends on its own"
    finally:
        gate.set()
        dlg.close()
        lib.close()


def test_the_wheel_walks_the_posts_when_not_zoomed(og_tmp, fresh_appdata):
    dlg, lib, m = _big_setup(og_tmp)
    try:
        v = _open(dlg, 0)
        _wheel(v.canvas, -120)
        assert v.row["work_id"] == "B2"
        _wheel(v.canvas, -60)
        assert v.row["work_id"] == "B2", "half a notch (a touchpad) waits for the rest"
        _wheel(v.canvas, -60)
        assert v.row["work_id"] == "B3"
        _wheel(v.canvas, 240)
        assert v.row["work_id"] == "B1"
        _wheel(v.canvas, 120)
        assert v.row["work_id"] == "B1" and v.status.text() == V.FIRST_POST
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_slideshow_moves_on_every_few_seconds_and_stops_at_the_end(og_tmp, fresh_appdata):
    dlg, lib, m = _big_setup(og_tmp)
    try:
        v = _open(dlg, 1)
        _key(v, Qt.Key_S)
        assert v.sliding and v._slide_timer.isActive() and v._slide_timer.interval() == V.SLIDE_S * 1000
        assert v.status.text() == V.SLIDE_ON.format(n=V.SLIDE_S)
        v._slide_tick()                                            # (the timer, faked)
        assert v.row["work_id"] == "B3" and v._slide_timer.isActive()
        v._slide_tick()
        assert v.row["work_id"] == "B4", "a video the window cannot play counts as a picture"
        v._slide_tick()
        assert not v.sliding and not v._slide_timer.isActive() and v.status.text() == V.SLIDE_END
        _key(v, Qt.Key_Home)
        _key(v, Qt.Key_S)
        assert v.sliding
        _key(v, Qt.Key_S)
        assert not v.sliding and not v._slide_timer.isActive() and v.status.text() == V.SLIDE_OFF
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_slideshow_plays_a_video_to_its_end_and_fullscreen_keeps_the_bar(og_tmp, player, opened):
    d = og_tmp / "dl" / "douyin" / "作者"
    _image(d / "20240103_P_1.jpg", 320, 240, "#3366aa")
    make_mp4(d / "20240102_V_1.mp4", seconds=1.0)
    _image(d / "20240101_Q_1.jpg", 320, 240, "#aa6633")
    lib = Library(og_tmp / "slide.db")
    lib.scan(og_tmp / "dl")
    dlg = LibraryDialog(lib, lambda: str(og_tmp / "dl"))
    dlg.resize(1020, 620)
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        v = _open(dlg, 1)
        assert v.row["work_id"] == "V" and _pump(lambda: v.player is not None and v.player.frames >= 2, 20)
        assert v.controls.isVisible()
        _key(v, Qt.Key_F11, settle=False)
        assert _pump(lambda: v.isFullScreen(), 5) and v.controls.isVisible() and not v.panel.isVisible()
        _key(v, Qt.Key_Escape, settle=False)
        assert _pump(lambda: not v.isFullScreen(), 5) and v.controls.isVisible() and v.panel.isVisible()
        _key(v, Qt.Key_S, settle=False)
        assert v.sliding and v.player.player.loops() == 1, "the video plays once during a slideshow"
        v._slide_tick()
        assert v.row["work_id"] == "V", "it waits for the video"
        assert _pump(lambda: v.row["work_id"] == "Q", 15), "the end of the video moves the slideshow on"
        v.stop_slideshow()
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_slideshow_reaching_a_video_plays_it_once_then_moves_on(og_tmp, player, opened):
    """The slideshow itself moves onto a video (循环 on, the default): it plays once, not in a loop, and its end moves
    the slideshow on; 循环 is back after the slideshow."""
    d = og_tmp / "dl" / "douyin" / "作者"
    _image(d / "20240103_P_1.jpg", 320, 240, "#3366aa")
    make_mp4(d / "20240102_V_1.mp4", seconds=0.5)
    _image(d / "20240101_Q_1.jpg", 320, 240, "#aa6633")
    lib = Library(og_tmp / "slide_onto.db")
    lib.scan(og_tmp / "dl")
    dlg = LibraryDialog(lib, lambda: str(og_tmp / "dl"))
    dlg.resize(1020, 620)
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        v = _open(dlg, 0)
        assert v.row["work_id"] == "P" and v._loop
        _key(v, Qt.Key_S, settle=False)
        v._slide_tick()                                            # (the timer, faked)
        assert v.row["work_id"] == "V"
        assert _pump(lambda: v.media_path.endswith("20240102_V_1.mp4"), 15)
        assert v.player.player.loops() == 1, "a video the slideshow reached plays once"
        assert _pump(lambda: v.row["work_id"] == "Q", 15), "its end moves the slideshow on"
        v.stop_slideshow()
        _close(v)
    finally:
        dlg.close()
        lib.close()


def test_slideshow_started_on_a_video_that_already_ended_moves_on(og_tmp, player, opened, fresh_appdata):
    """循环 off: the video was watched to its end, then S - no end is coming any more, so the slideshow must not wait
    for one."""
    st = QSettings(str(fresh_appdata / V.UI_STATE_FILE), QSettings.IniFormat)
    st.setValue("viewer/loop", False)
    st.sync()
    d = og_tmp / "dl" / "douyin" / "作者"
    _image(d / "20240103_P_1.jpg", 320, 240, "#3366aa")
    make_mp4(d / "20240102_V_1.mp4", seconds=0.5)
    _image(d / "20240101_Q_1.jpg", 320, 240, "#aa6633")
    lib = Library(og_tmp / "slide_end.db")
    lib.scan(og_tmp / "dl")
    dlg = LibraryDialog(lib, lambda: str(og_tmp / "dl"))
    dlg.resize(1020, 620)
    dlg.show()
    try:
        assert dlg.wait_idle(10)
        v = _open(dlg, 1)
        assert v.row["work_id"] == "V" and not v._loop
        mp = None

        def ended() -> bool:
            nonlocal mp
            if v.player is None:
                return False
            mp = type(v.player.player)
            return v.player.player.mediaStatus() == mp.MediaStatus.EndOfMedia
        assert _pump(ended, 20), "the video played to its end"
        _key(v, Qt.Key_S, settle=False)
        assert v.sliding and v.row["work_id"] == "V"
        v._slide_tick()                                            # (the timer, faked)
        assert v.row["work_id"] == "Q", "the video had ended already: the next post"
        v.stop_slideshow()
        _close(v)
    finally:
        dlg.close()
        lib.close()


# ====================================================================== themes (last: styles the shared QApplication)
def test_viewer_in_light_and_dark_theme(og_tmp, fresh_appdata, app):
    """Built under the real application style sheet + palette (``apply_theme``: the window flags set in the
    constructor already trigger a style change), in both themes, and following a live theme switch."""
    from PySide6.QtGui import QFont, QPalette

    from cozone.gui import app as gui_app

    pristine = (app.style().name(), QPalette(app.palette()), app.styleSheet(), QFont(app.font()))
    dlg, lib, dl = _setup(og_tmp)
    try:
        backdrop = {}
        for theme in ("light", "dark"):
            gui_app.apply_theme(theme)
            QApplication.processEvents()
            v = _open(dlg, 2)                                      # the video post: ▶ on the bare backdrop
            assert v.canvas.video
            backdrop[theme] = v.canvas.grab().toImage().pixelColor(5, 5).name()
            assert backdrop[theme] == LD.ui_hex("thumb_bg", dark=theme == "dark")
            assert v.status.styleSheet() == f"color: {LD.ui_hex('warn', dark=theme == 'dark')}"
            assert v.link.text() == "原链接：（无）"
            _key(v, Qt.Key_Home)                                   # W1 has a source link
            assert LD.ui_hex("running", dark=theme == "dark") in v.link.text()
            if theme == "light":
                gui_app.apply_theme("dark")                        # switched while open: the colours follow
                QApplication.processEvents()
                assert v.status.styleSheet() == f"color: {LD.ui_hex('warn', dark=True)}"
                assert LD.ui_hex("running", dark=True) in v.link.text()
            _close(v)
        assert backdrop["light"] != backdrop["dark"]
    finally:
        dlg.close()
        lib.close()
        style, palette, sheet, font = pristine
        app.setStyleSheet(sheet)
        app.setStyle(style)
        app.setPalette(palette)
        app.setFont(font)

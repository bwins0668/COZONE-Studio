"""v0.17 G1: the link box's other ways in, its preview and 开始下载.

* drops on the box's viewport and on the window: text, a browser drag (text/plain + text/uri-list), a .torrent, a
  .txt of 3 links, a .csv of 500 links (the bulk import), a GBK .txt, a mixed drop, a folder;
* the clipboard watch (dataChanged queued as on Windows, ``ownsClipboard`` replaced): what was cut in the box does
  not come back, OmniGrab's own copies stay out, a 250-line log stays out, a text over 64 KB is ignored silently, a
  prefix is no repeat, and only links of a built-in platform come in;
* the 识别到 line pinned for 0 / 1 / 2 / 30 links; 30 links spread over 233 lines take the normal path; >= 200 links
  give the bulk line, and 开始下载 hands them to the bulk import without a question;
* a malformed link (``http://[x``) never raises; 其他网站 links in the preview with a fake matcher (the 47 MB of
  extractors are never loaded here); 开始下载 makes 'sites' tasks of ok / undecided ones and lists the refused;
* settings.json held by another program: 开始下载 still clears the box and tells ``_write_failed('settings', …)``.

Offscreen, in-process Qt; a fresh %APPDATA% per test; no network (``router.resolve_short`` replaced).
"""
from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPointF, QUrl, Qt
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QGuiApplication
from PySide6.QtWidgets import QApplication

from cozone.core import durable, router
from cozone.core import sites as SITES
from cozone.core import torrent_meta as TM
from cozone.core.settings import Settings, app_dir
from cozone.gui import main_window as mw
from cozone.gui import mw_input as MI
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

_spec = importlib.util.spec_from_file_location("fault_inject", Path(__file__).parent / "tools" / "fault_inject.py")
FI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FI)

IG = "https://www.instagram.com/nasa/"
XP = "https://x.com/nasa/status/1850000000000000001"
TT = "https://www.tiktok.com/@scout2015"
OTHER = "https://example-video-site.test/watch/123"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(router, "resolve_short", lambda url, proxy=None, timeout=15: "")
    monkeypatch.setattr(durable, "_sleep", lambda s: None)


@pytest.fixture
def bt_open():
    """v0.44: the .torrent drop contract predates the retirement; opt this test back into the open gate."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(True)
    yield
    bt_policy.override_bt_enabled(None)


@pytest.fixture
def win(fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    s.max_tasks = 0
    w = MainWindow(s)
    w._set_paused(True)
    w.boxes = []
    yield w
    w.hide()
    w._status_timer.stop()
    w._shutdown()  # includes v019 input/path/controller shutdown before this profile fixture ends


@pytest.fixture
def boxes(monkeypatch):
    """The warnings 开始下载 shows (title, text)."""
    got: list = []
    monkeypatch.setattr(MI.QMessageBox, "warning", lambda parent, title, text, *a, **k: got.append((title, text)))
    return got


def _torrent(folder: Path, name: str) -> Path:
    info = {b"name": name.encode(), b"piece length": 16384, b"length": 1000, b"pieces": b"\0" * 20}
    p = folder / f"{name}.torrent"
    p.write_bytes(TM.bencode({b"info": info, b"announce": b"http://127.0.0.1:9/announce"}))
    return p


def _drop(widget, mime: QMimeData, pos=(10, 10)) -> None:
    pt = QPointF(*pos)
    acts = Qt.CopyAction | Qt.MoveAction
    for ev in (QDragEnterEvent(pt.toPoint(), acts, mime, Qt.LeftButton, Qt.NoModifier),
               QDragMoveEvent(pt.toPoint(), acts, mime, Qt.LeftButton, Qt.NoModifier),
               QDropEvent(pt, acts, mime, Qt.LeftButton, Qt.NoModifier)):
        QApplication.sendEvent(widget, ev)
    QApplication.processEvents()


def _drop_on_window(w, mime: QMimeData) -> None:
    w.dropEvent(QDropEvent(QPointF(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
    QApplication.processEvents()


def _files(*paths) -> QMimeData:
    m = QMimeData()
    m.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
    return m


# ====================================================================== drops
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.parametrize("where", ["viewport", "window"])
def test_text_and_browser_drags(win, where):
    w = win
    target = (lambda m: _drop(w.input.viewport(), m)) if where == "viewport" else (lambda m: _drop_on_window(w, m))
    m = QMimeData()
    m.setText("看这个 " + IG)
    target(m)
    assert w.input.toPlainText() == IG + "\n"
    m = QMimeData()
    m.setText(XP)
    m.setUrls([QUrl(XP)])
    w.input.moveCursor(w.input.textCursor().MoveOperation.End)
    if where == "viewport":                                               # (dropped below the text)
        r = w.input.cursorRect()
        _drop(w.input.viewport(), m, (r.center().x(), r.center().y()))
    else:
        target(m)
    assert w.input.toPlainText().splitlines() == [IG, XP]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.parametrize("where", ["viewport", "window"])
def test_dropped_files(bt_open, win, og_tmp, where, monkeypatch):
    w = win
    target = (lambda m: _drop(w.input.viewport(), m)) if where == "viewport" else (lambda m: _drop_on_window(w, m))
    from cozone.core.receipt_store import ReceiptStore
    receipts, messages = [], []
    notify = w.notify
    def note(text, **kwargs):
        messages.append(text)
        return notify(text, **kwargs)
    monkeypatch.setattr(w, 'notify', note)
    w.s.use_system_proxy = False
    w._input_controller_obj().receipt_ready.connect(receipts.append)
    def receive(*paths):
        before = len(receipts)
        original = {path: path.read_bytes() for path in paths if path.suffix in ('.txt', '.csv')}
        target(_files(*paths))
        assert qt_helpers_wait(lambda: len(receipts) > before and w._bulk_dialog._import_worker is None)
        assert w.input.toPlainText() == '' and not w._bulk_dispatcher.task_ids
        assert all(path.read_bytes() == content for path, content in original.items())
        return [ReceiptStore(w._bulk_store).summary(batch_id) for batch_id in receipts[-1].batch_ids]
    # a .torrent: the torrent import (its magnet goes into the box)
    t = _torrent(og_tmp, "ubuntu")
    target(_files(t))
    assert w.input.toPlainText().startswith("magnet:?xt=urn:btih:")
    # (v0.26.2: a window drop also emits the web-link summary afterwards, which can overtake the seed notice;
    # the seed feedback is pinned over the whole notify sequence - see the suite report's notice-order note.)
    assert any("已添加 1 个种子" in text for text in messages)
    w.input.clear()
    # .19: every TXT/CSV is read off-thread and receives a paused, exact-count receipt.
    txt = og_tmp / "links.txt"
    txt.write_text(f"第一个 {IG}\n{XP}\r\n{TT}\n", "utf-8")
    first = receive(txt)[0]
    assert (first['accepted'], first['duplicates'], first['state']) == (3, 0, 'paused')
    again = receive(txt)[0]                                             # active cross-batch keys stay unique
    assert (again['accepted'], again['duplicates']) == (0, 3)
    assert w._bulk_store.get_batch(first['batch_id'])['pending'] == 3
    # a GBK .txt and a UTF-8 one with a BOM
    gbk = og_tmp / "中文.txt"
    gbk.write_bytes(f"作者主页：{IG}\n".encode("gbk"))
    gb_receipt = receive(gbk)[0]
    assert (gb_receipt['accepted'], gb_receipt['duplicates']) == (0, 1)
    bom = og_tmp / "bom.csv"
    bom.write_bytes("\ufeffurl,名字\n".encode("utf-8") + f"{XP},某人\n".encode("utf-8"))
    bom_receipt = receive(bom)[0]
    assert (bom_receipt['duplicates'], bom_receipt['invalid_records']) == (1, 1)
    # a .csv of 500 links: the bulk import, nothing typed into the box
    big = og_tmp / "big.csv"
    big.write_text("\n".join(f"https://www.instagram.com/u{i}/" for i in range(500)) + "\n", "utf-8")
    large = receive(big)[0]
    assert (large['accepted'], large['state']) == (500, 'paused')
    # more than 64 KB: the bulk import too
    huge = og_tmp / "huge.txt"
    huge.write_text("说明文字很长\n" * 7000 + IG + "\n", "utf-8")
    huge_receipt = receive(huge)[0]
    assert (huge_receipt['duplicates'], huge_receipt['invalid_records']) == (1, 7000)
    # a folder / another file
    # (v0.26.2 wording: the unsupported-file hint says 网页链接 and no longer names .torrent - kept as the
    # current product wording even with the gate open; see the suite report's wording-drift note.)
    target(_files(og_tmp / "sub_folder_missing", og_tmp))
    assert w.notices.current == "只能拖入网页链接、.txt、.csv、.url 或 .webloc 文件"
    doc = og_tmp / "a.docx"
    doc.write_bytes(b"PK")
    target(_files(doc))
    assert w.notices.current == "只能拖入网页链接、.txt、.csv、.url 或 .webloc 文件"
    # A mixed drop receives both lists in one operation and still reports unsupported files.
    second = og_tmp / "second.txt"
    second.write_text(TT + "\n", "utf-8")
    mixed = receive(txt, second, doc)
    assert len(mixed) == 2 and [row['duplicates'] for row in mixed] == [3, 1]
    assert any('正在后台读取 2 个文件' in text and
               '1 个文件没有导入（只能拖入网页链接、.txt、.csv、.url 或 .webloc 文件）' in text for text in messages)
    w._stop_bulk()


def test_a_busy_bulk_import_is_told(win, og_tmp, monkeypatch):
    w = win
    received = []
    monkeypatch.setattr(w, "_bulk_import_files", lambda paths: received.append(tuple(paths)) or False)
    big = og_tmp / "big.csv"
    big.write_text("\n".join(f"https://www.instagram.com/u{i}/" for i in range(250)), "utf-8")
    original = big.read_bytes()
    w.input.setPlainText('keep current input')
    w._dropped_files([str(big)])
    assert received == [(str(big),)]
    assert w.notices.current == '正在整理另一批链接，请先等待或取消；本次文件尚未读入'
    assert w.input.toPlainText() == 'keep current input' and big.read_bytes() == original


def test_files_pasted_with_ctrl_v_go_the_way_of_a_drop(win, og_tmp, monkeypatch):
    w = win
    got: list = []
    monkeypatch.setattr(w, "_dropped_files", lambda paths: got.append(list(paths)))
    w.input.files_dropped.disconnect()
    w.input.files_dropped.connect(w._dropped_files)
    QGuiApplication.clipboard().setMimeData(_files(og_tmp / "links.txt"))
    w.input.paste()
    assert len(got) == 1 and got[0][0].replace("/", "\\").endswith("links.txt") and w.input.toPlainText() == ""
    w._paste()                                                            # the 粘贴 button too
    assert len(got) == 2


# ====================================================================== the clipboard watch
class _Owns:
    value = False


@pytest.fixture
def watch(win, monkeypatch):
    """The clipboard watch as on Windows: dataChanged arrives queued; ``ownsClipboard`` says what we set."""
    w = win
    w.s.watch_clipboard = True
    cb = QGuiApplication.clipboard()
    try:
        cb.dataChanged.disconnect(w._on_clipboard)
    except (RuntimeError, TypeError):
        pass
    cb.dataChanged.connect(w._on_clipboard, Qt.QueuedConnection)
    monkeypatch.setattr(type(cb), "ownsClipboard", lambda self: _Owns.value)
    yield w
    cb.dataChanged.disconnect(w._on_clipboard)
    cb.dataChanged.connect(w._on_clipboard)
    _Owns.value = False


def _copy(text: str, ours: bool = False) -> None:
    _Owns.value = ours
    QGuiApplication.clipboard().setText(text)
    QApplication.processEvents()
    QApplication.processEvents()


def test_the_clipboard_watch(watch):
    w = watch
    _copy("看看 " + IG)
    assert w.input.toPlainText() == IG + "\n" and w.notices.current == "已从剪贴板添加 1 个链接"
    _copy(XP, ours=True)                                                  # OmniGrab's own copy / Ctrl+C in the box
    assert w.input.toPlainText() == IG + "\n"
    # Ctrl+X of a line in the box: it does not come back
    w.input.selectAll()
    _Owns.value = True
    w.input.cut()
    QApplication.processEvents()
    QApplication.processEvents()
    assert w.input.toPlainText() == ""
    _Owns.value = False
    # a 250-line log with links in it: only its links, never the log
    log = "\n".join(f"2026-11-12 10:{i % 60:02d} 下载 https://www.instagram.com/p/C{i:08d}/ 完成" for i in range(250))
    _copy(log)
    lines = w.input.toPlainText().splitlines()
    assert len(lines) == 250 and all(ln.startswith("https://www.instagram.com/p/C") for ln in lines)
    w.input.clear()
    # more than 64 KB: ignored, silently
    before = w.notices.current
    _copy("x" * 70_000 + " " + TT)
    assert w.input.toPlainText() == "" and w.notices.current == before
    # 其他网站 and unknown links never come from the clipboard
    _copy(OTHER)
    assert w.input.toPlainText() == ""
    # a prefix is no repeat; a repeat is not told
    _copy("https://x.com/nasa")
    _copy("https://x.com/nasa_fan")
    assert w.input.toPlainText().splitlines() == ["https://x.com/nasa", "https://x.com/nasa_fan"]
    told = w.notices.current
    _copy("https://twitter.com/nasa/")
    assert w.input.toPlainText().splitlines() == ["https://x.com/nasa", "https://x.com/nasa_fan"]
    assert w.notices.current == told


# ====================================================================== the 识别到 line
def _preview(w, text: str) -> str:
    w.input.setPlainText(text)
    QApplication.processEvents()
    w._preview_links()  # v0.18 typing is debounced; test the explicit preview independently of the timer
    return w._preview_full


def test_the_preview_counts_first(win, monkeypatch):
    w = win
    monkeypatch.setattr(SITES, "match_cached", lambda url: SITES.SiteMatch(url, "ok", site="example-video-site.test"))
    assert _preview(w, "") == "" and _preview(w, "只有文字") == ""
    assert _preview(w, IG) == "识别到：Instagram·主页"
    assert _preview(w, f"{IG}\n{XP}") == "识别到 2 个链接：Instagram 主页 1 · X / Twitter 单个 1"
    thirty = ([f"https://www.instagram.com/user{i}/" for i in range(8)] + [f"https://x.com/u{i}" for i in range(6)]
              + [f"https://www.douyin.com/user/MS4wLjABAAAA{i}" for i in range(5)]
              + ["https://instagram.com/user0", "https://instagram.com/USER1/"]          # 2 repeats
              + ["https://example-video-site.test/watch/1", "https://example-video-site.test/watch/2"]
              + [f"https://www.tiktok.com/@t{i}" for i in range(7)])
    assert len(thirty) == 30
    text = _preview(w, "\n".join(thirty))
    assert text == ("识别到 30 个链接（⚠ 2 个重复会合并）：Instagram 主页 10 · TikTok 主页 7 · X / Twitter 主页 6 · "
                    "抖音 主页 5 · 其他网站 2")
    tip = w.preview.toolTip()
    assert tip.startswith(text + "\n\n")
    assert "其他网站·example-video-site.test  https://example-video-site.test/watch/1" in tip
    assert len(tip.split("\n\n", 1)[1].splitlines()) == 30


def test_warnings_go_in_front(win, monkeypatch):
    w = win
    monkeypatch.setattr(SITES, "match_cached",
                        lambda url: SITES.SiteMatch(url, "login", site="needs-login.test", reason="这个网站要登录"))
    w.sched.add(MI.TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir=w.s.out_dir))
    text = _preview(w, "\n".join([IG, TT, "https://needs-login.test/a", "https://example.test/x.torrent",
                                  "https://instagram.com/nasa"]))
    assert text == "识别到 5 个链接（⚠ 2 个不支持 · 1 个已在队列中 · 1 个重复会合并）：Instagram 主页 2 · TikTok 主页 1"
    assert "⚠ 这个网站要登录  https://needs-login.test/a" in w.preview.toolTip()


def test_thirty_links_in_233_lines_take_the_normal_path(win):
    w = win
    lines = []
    for i in range(233):
        lines.append(f"https://www.instagram.com/spread{i}/" if i % 8 == 0 and len(lines) < 233 else f"说明 {i}")
    links = [ln for ln in lines if ln.startswith("https")]
    assert len(links) == 30 and len(lines) == 233
    assert _preview(w, "\n".join(lines)) == ("识别到 30 个链接：Instagram 主页 30；每个主页之后休息 30–90 秒，"
                                           "30 个主页至少多用约 15–44 分钟")


def test_two_hundred_links_go_to_the_bulk_import(win, monkeypatch):
    w = win
    text = "\n".join(f"https://www.instagram.com/many{i}/" for i in range(200))
    assert _preview(w, text) == "识别到 200 个链接：点「开始下载」转入批量导入（后台整理、去重，可在批量管理暂停）"
    calls: list = []
    monkeypatch.setattr(w, "_bulk_add_text", lambda t, force=False, **kw:
                        calls.append((len(t), force, kw)) or True)
    asked: list = []
    monkeypatch.setattr(MI.QMessageBox, "question", lambda *a, **k: asked.append(a))
    w._add_tasks()
    assert len(calls) == 1 and calls[0][:2] == (len(text), True)
    assert calls[0][2] == dict(start_when_ready=True, intent_id=w._input_controller_obj().receipt.intent_id)
    assert w._input_controller_obj().receipt.state == 'importing'
    assert asked == [] and not w.sched.tasks and w.input.toPlainText() == text
    w.input.setPlainText("\n".join(f"https://www.instagram.com/few{i}/ 说明" for i in range(150)) + "\n" * 100)
    calls.clear()
    w._add_tasks()                                                        # 250 lines, 150 links: the normal path
    assert calls == [] and len(w.sched.tasks) == 150


def test_more_than_six_links_resolve_no_short_link(win, monkeypatch):
    w = win
    calls: list = []
    monkeypatch.setattr(router, "resolve_short", lambda url, proxy=None, timeout=15, **kw: calls.append(url) or url)
    shorts = [f"https://v.douyin.com/Ab{i}/" for i in range(7)]
    _preview(w, "\n".join(shorts))
    assert calls == [] and not w._short_timer_obj().isActive()
    w._resolve_preview_shorts()
    assert qt_helpers_wait(lambda: not w._input_controller_obj().busy)
    assert calls == shorts and not w._short_timer_obj().isActive()
    assert not w.sched.tasks and w.input.toPlainText() == '\n'.join(shorts)


# ====================================================================== bad links, 其他网站
def test_a_malformed_link_never_raises(win, boxes):
    w = win
    hooks: list = []
    old = sys.excepthook
    sys.excepthook = lambda *a: hooks.append(a)
    try:
        w.input.setPlainText("http://[x")
        QApplication.processEvents()
        w.input.setPlainText("see http://[x and https://x.com/nasa")
        QApplication.processEvents()
        w._add_tasks()
    finally:
        sys.excepthook = old
    assert hooks == []
    assert [t.spec.url for t in w.sched.tasks.values()] == ["https://x.com/nasa"]
    receipt = w._input_controller_obj().receipt
    assert not boxes and receipt.items[0].status == 'refused'
    assert receipt.items[0].url == 'http://[x' and receipt.items[0].reason == '无法解析的链接'
    assert w.input.toPlainText() == 'see http://[x and '
    w.input.setPlainText("http://[x\nhttps://x.com/a")
    w._preview_links()
    assert w._preview_full == "识别到 2 个链接（⚠ 1 个不支持）：X / Twitter 主页 1"
    assert "⚠ 无法解析的链接  http://[x" in w.preview.toolTip()
    assert MI.new_platform_key("http://[x") == "" and not MI.is_builtin_link("http://[x")


def test_sites_links_are_judged_in_the_background(win, monkeypatch):
    w = win
    # (another test of the same process may have loaded the extractors already: only this test's judging counts)
    loaded_before = "gallery_dl" in sys.modules
    known: dict = {}
    asked: list = []
    release_match = threading.Event()
    gui_thread = threading.get_ident()

    def cached(url):
        return known.get(url)

    def match(url):
        assert threading.get_ident() != gui_thread, "site matching must stay off the GUI thread"
        assert release_match.wait(5), "test did not release the matcher"
        asked.append(url)
        return SITES.SiteMatch(url, "ok", site="example-video-site.test", kind="single")

    monkeypatch.setattr(SITES, "match_cached", cached)
    monkeypatch.setattr(SITES, "match", lambda url: known.setdefault(url, match(url)))
    links = [f"https://example-video-site.test/watch/{i}" for i in range(25)]
    try:
        w.input.setPlainText(links[0])
        QApplication.processEvents()
        w._preview_links()
        analysis = w._input_controller_obj().analysis
        assert len(analysis.rows) == 1 and analysis.rows[0].decision == 'needs_judgement'
        assert analysis.rows[0].candidate.raw_url == links[0] and not w.sched.tasks
    finally:
        release_match.set()
    assert qt_helpers_wait(lambda: w._preview_full == "识别到：其他网站·example-video-site.test")
    assert asked == links[:1]
    w.input.setPlainText("\n".join(links))
    QApplication.processEvents()
    w._preview_links()
    assert w._input_controller_obj().analysis.counts['total'] == 25
    assert qt_helpers_wait(lambda: len(asked) == 25 and not w._sites_busy)  # wait for GUI delivery, not only worker writes
    assert len(set(asked)) == 25 and not w._sites_busy
    assert qt_helpers_wait(lambda: w._preview_full == "识别到 25 个链接：其他网站 25")
    assert "gallery_dl" not in sys.modules or loaded_before, "the fake matcher was asked: nothing may load gallery-dl"


def qt_helpers_wait(cond, timeout: float = 5.0) -> bool:
    import time

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


def test_start_download_makes_sites_tasks_and_keeps_the_refused(win, boxes, monkeypatch):
    w = win
    verdicts = {"https://ok-site.test/v/1": SITES.SiteMatch("https://ok-site.test/v/1", "ok", site="ok-site.test"),
                "https://login-site.test/v/2": SITES.SiteMatch("https://login-site.test/v/2", "login",
                                                               site="login-site.test", reason="这个网站要登录")}
    monkeypatch.setattr(SITES, "match_cached", lambda url: verdicts.get(url))
    monkeypatch.setattr(SITES, "match", lambda url: verdicts.get(url) or SITES.SiteMatch(url, 'ok', kind='single'))
    w.input.setPlainText("\n".join([IG, "https://ok-site.test/v/1", "https://login-site.test/v/2",
                                    "https://not-judged.test/v/3"]))
    w._add_tasks()
    assert qt_helpers_wait(lambda: not w._input_controller_obj().busy)
    by = {t.spec.url: t.spec.platform for t in w.sched.tasks.values()}
    assert by == {IG: "instagram", "https://ok-site.test/v/1": "sites", "https://not-judged.test/v/3": "sites"}
    assert w.input.toPlainText() == "\n\nhttps://login-site.test/v/2\n"  # exact original separators retained
    receipt = w._input_controller_obj().receipt
    assert not boxes and [item.status for item in receipt.items] == ['added', 'added', 'refused', 'added']
    assert receipt.items[2].url == 'https://login-site.test/v/2' and receipt.items[2].reason == '这个网站要登录'
    assert set(receipt.task_ids) == set(w.sched.tasks)
    assert w.input.hasFocus() or not w.isVisible()


def test_built_in_links_only_load_no_extractor(win):
    w = win
    before = {m for m in sys.modules if m.split(".")[0] in ("gallery_dl", "yt_dlp")}
    _preview(w, f"{IG}\n{XP}\n{TT}")
    w._add_tasks()
    after = {m for m in sys.modules if m.split(".")[0] in ("gallery_dl", "yt_dlp")}
    assert after == before


# ====================================================================== settings.json that cannot be written
def test_start_download_goes_on_when_settings_cannot_be_written(win, monkeypatch):
    w = win
    failed: list = []
    monkeypatch.setattr(w, "_write_failed", lambda what, exc: failed.append((what, type(exc).__name__)))
    w.s.save()
    path = app_dir() / "settings.json"
    w.input.setPlainText(f"{IG}\nhttps://not-a-platform.test/x")
    monkeypatch.setattr(SITES, "match_cached",
                        lambda url: SITES.SiteMatch(url, "unsupported", reason="不支持这个网站"))
    told: list = []
    monkeypatch.setattr(MI.QMessageBox, "warning", lambda parent, title, text, *a, **k: told.append(title))
    with FI.hold_open(path):
        w._add_tasks()
    assert [t.spec.url for t in w.sched.tasks.values()] == [IG]
    assert w.input.toPlainText() == "\nhttps://not-a-platform.test/x" and told == []
    receipt = w._input_controller_obj().receipt
    assert [item.status for item in receipt.items] == ['added', 'refused']
    assert receipt.items[1].reason == '不支持这个网站'
    assert failed and failed[0][0] == "settings"


def test_a_save_that_raises_never_undoes_start_download(win, monkeypatch):
    w = win
    failed: list = []
    monkeypatch.setattr(w, "_write_failed", lambda what, exc: failed.append((what, str(exc))))

    def boom():
        raise OSError("磁盘已满")

    monkeypatch.setattr(w.s, "save", boom)
    w.input.setPlainText(IG)
    w._add_tasks()
    assert w.input.toPlainText() == "" and len(w.sched.tasks) == 1 and failed == [("settings", "磁盘已满")]


# ====================================================================== P1: Ctrl+V anywhere, paused platforms
def test_ctrl_v_outside_any_text_box_pastes_into_the_link_box(win):
    from PySide6.QtTest import QTest

    w = win
    w.show()
    w.table.setFocus()
    QApplication.processEvents()
    QGuiApplication.clipboard().setText("看 " + IG)
    QTest.keyClick(w.table, Qt.Key_V, Qt.ControlModifier)
    QApplication.processEvents()
    assert w.input.toPlainText() == IG + "\n" and w.input.hasFocus()
    w.search.setFocus()                                                   # the search box keeps its own paste
    QGuiApplication.clipboard().setText(XP)
    QTest.keyClick(w.search, Qt.Key_V, Qt.ControlModifier)
    QApplication.processEvents()
    assert w.search.text() == XP and w.input.toPlainText() == IG + "\n"


def test_links_for_a_paused_platform_are_told(win):
    w = win
    w._pause_platform("instagram")
    w.input.setPlainText(f"{IG}\nhttps://www.instagram.com/esa/\n{XP}")
    w._add_tasks()
    receipt = w._input_controller_obj().receipt
    assert receipt.counts == {'added': 3} and set(receipt.task_ids) == set(w.sched.tasks)
    instagram = [item for item in receipt.items if w.sched.tasks[item.task_id].spec.platform == 'instagram']
    assert len(instagram) == 2 and all('平台已暂停' in item.wait_reason for item in instagram)
    assert all('平台已暂停' not in item.wait_reason for item in receipt.items if item not in instagram)
    assert w._resume_platform('instagram') == 0 and "instagram" not in w.sched.paused_platforms()
    assert set(receipt.task_ids) == set(w.sched.tasks) and all(t.proc is None for t in w.sched.tasks.values())

"""v0.93: the portal with two sections, the picture queue, the reader and the 漫画 section (offscreen, fakes only)."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from cozone.core import comic_downloads as D
from cozone.core.comic_models import (Chapter, ChapterPage, ComicDetail, ComicError, ComicItem, ComicPage, PageRef)
from cozone.core.comic_store import ComicStore, Download
from cozone.gui.studio import comic_section as S
from cozone.gui.studio import db_portal as P
from cozone.gui.studio.comic_reader import ComicReader
from cozone.gui.studio.db_section import DbSectionPage, DbSectionProvider, register_db_section, reset_db_sections
from cozone.gui.studio.section_kit import PictureQueue, decode
from test_v093_comic_core import ID, ID2, png


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def wait(fn, ms=5000):
    end = time.monotonic() + ms / 1000
    while time.monotonic() < end:
        QApplication.processEvents()
        if fn():
            return True
        time.sleep(0.005)
    return False


# ---------------------------------------------------------------- portal
class Page(DbSectionPage):
    def __init__(self, uses_escape=0):
        super().__init__()
        self.left = uses_escape

    def handle_escape(self):
        self.left -= 1
        return self.left >= 0


@pytest.fixture
def portal(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QWidget

    from cozone.core import settings

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    reset_db_sections()
    host = QWidget()
    host.resize(800, 600)
    host.show()
    box = SimpleNamespace(host=host, pages={}, fail=set())

    def add(key, order, **kw):
        def make(_portal):
            if key in box.fail:
                raise RuntimeError("no")
            box.pages[key] = Page(**kw)
            return box.pages[key]
        register_db_section(DbSectionProvider(key=key, title=key.upper(), order=order, factory=make))

    box.add, box.open = add, lambda: P.open_portal(host)
    yield box
    P.close_portal(host)
    host.close()
    reset_db_sections()
    P.register_default_db_sections()


def test_a_failed_section_puts_the_segment_back_and_offers_retry(portal):
    portal.add("a", 1)
    portal.add("b", 2)
    portal.fail.add("b")
    p = portal.open()
    p.portal_bar.segment._buttons["b"].click()
    assert p.active_section_key() == "a" == p.portal_bar.segment.current
    assert p.notice.isVisible() and p.notice_label.text() == "「B」没打开，可重试"
    portal.fail.clear()
    p.notice_retry.click()
    assert p.active_section_key() == "b" == p.portal_bar.segment.current and not p.notice.isVisible()


def test_the_last_section_comes_back_and_a_broken_one_falls_back(portal):
    portal.add("a", 1)
    portal.add("b", 2)
    p = portal.open()
    assert p.active_section_key() == "a"
    p.switch_section("b")
    P.close_portal(portal.host)
    assert portal.open().active_section_key() == "b"
    P.close_portal(portal.host)
    portal.fail.add("b")
    p = portal.open()
    assert p.active_section_key() == "a" and p.notice.isVisible()
    P.close_portal(portal.host)
    P._remember_section("gone")
    assert portal.open().active_section_key() == "a"


def test_escape_belongs_to_the_section_first(portal):
    portal.add("a", 1, uses_escape=2)
    p = portal.open()
    for _ in range(2):
        QTest.keyClick(p, Qt.Key_Escape)
        assert not p._closing
    QTest.keyClick(p, Qt.Key_Escape)
    assert p._closing


def test_a_section_without_the_escape_hook_still_closes(portal):
    register_db_section(DbSectionProvider(key="x", title="X", factory=lambda _p: DbSectionPage()))
    p = portal.open()
    QTest.keyClick(p, Qt.Key_Escape)
    assert p._closing


def test_reserved_dots_only_while_there_is_one_section(portal):
    register_db_section(DbSectionProvider(key="later", enabled=False))
    portal.add("a", 1)
    p = portal.open()
    assert len(p.findChildren(QLabel, "dbPortalReserved")) == 1
    P.close_portal(portal.host)
    portal.add("b", 2)
    assert portal.open().portal_bar.placeholder_dots == []


def test_switching_a_hundred_times_builds_each_page_once(portal):
    portal.add("a", 1)
    portal.add("b", 2)
    p = portal.open()
    first = dict(portal.pages)
    for i in range(100):
        assert p.switch_section("b" if i % 2 else "a")
    assert p.section_stack.count() == 2 and portal.pages["a"] is first["a"]


def test_the_default_table_offers_comics():
    reset_db_sections()
    P.register_default_db_sections()
    from cozone.gui.studio.db_section import iter_db_sections
    # v1.1.1: 精选专线 joined the default table beside JavDB / 漫画 / 聚合视频
    assert [(p.key, p.title) for p in iter_db_sections() if p.enabled] == [
        ("javdb", "JavDB"), ("comic", "漫画"), ("vhub", "聚合视频"), ("p5vod", "精选专线"),
    ]


# ---------------------------------------------------------------- picture queue
def test_done_runs_in_the_gui_thread_and_decodes(qapp):
    q = PictureQueue(lambda k, stop: png(30, 20))
    seen = []
    q.ready.connect(lambda k: seen.append((k, threading.current_thread() is threading.main_thread())))
    q.want([1, 2])
    assert wait(lambda: len(seen) == 2) and all(t for _k, t in seen) and q.image(1).width() == 30
    q.close()


def test_unwanted_work_is_dropped_and_the_limit_holds(qapp):
    gate, lock, running, peak, started = threading.Event(), threading.Lock(), [0], [0], []

    def fetch(k, stop):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            started.append(k)
        while not gate.is_set() and not stop():
            time.sleep(0.005)
        with lock:
            running[0] -= 1
        return png()

    q = PictureQueue(fetch, limit=2)
    q.want([1, 2, 3, 4])
    assert wait(lambda: len(started) == 2)
    q.want([9])
    assert wait(lambda: 9 in started)
    gate.set()
    assert wait(lambda: q.image(9) is not None)
    QApplication.processEvents()
    assert q.image(1) is None and 3 not in started and peak[0] <= 3
    q.close()


def test_the_byte_budget_evicts_old_pictures_but_never_the_visible(qapp):
    asked = []
    q = PictureQueue(lambda k, stop: asked.append(k) or png(100, 100), budget=100 * 100 * 4 * 3)
    q.want([0], keep={0})
    assert wait(lambda: q.image(0) is not None)
    each = q.image(0).sizeInBytes()
    q._budget = each * 3
    for i in range(1, 9):
        q.want([0, i], keep={0})
        assert wait(lambda i=i: q.image(i) is not None)
        assert q.used() <= each * 3
    assert q.image(0) is not None and q.image(1) is None and asked.count(0) == 1
    q.close()


def test_a_result_that_was_already_on_its_way_is_ignored(qapp, monkeypatch):
    from cozone.gui.studio import section_kit

    monkeypatch.setattr(section_kit, "disconnect_all", lambda *_a: None)
    gate, seen = threading.Event(), []
    q = PictureQueue(lambda k, stop: gate.wait(3) and png(3, 3))
    q.ready.connect(seen.append)
    q.want([1])
    q.want([])
    gate.set()
    QTest.qWait(80)
    assert seen == [] and q.image(1) is None
    q.close()


def test_an_answer_that_was_already_on_its_way_never_replaces_the_new_one(section, monkeypatch):
    monkeypatch.setattr(S, "disconnect_all", lambda *_a: None)
    s, gate = section(), threading.Event()
    real = s.online.search
    s.online.search = lambda q, p, c: (gate.wait(3) if q == "old" else None, real(q, p, c))[1]
    s.where._buttons["online"].click()
    assert wait(lambda: s._worker is None)
    s.search.setText("old")
    s._search(1)
    old = s._worker
    s.search.setText("none")
    s._search(1)
    assert wait(lambda: s._worker is None)
    old.done.emit(real("old", 1, None), None)
    gate.set()
    QTest.qWait(50)
    assert s.empty.title_lbl.text() == "没有找到"


def test_errors_stay_until_retried_and_hide_internals(qapp):
    n = [0]

    def fetch(k, stop):
        n[0] += 1
        if n[0] == 1:
            raise ComicError("这页暂时取不到，可重试")
        if n[0] == 2:
            raise OSError("C:/Users/secret/host:443")
        return png()

    q = PictureQueue(fetch)
    q.want([1])
    assert wait(lambda: q.error(1)) and q.error(1) == "这页暂时取不到，可重试"
    q.want([1])
    QTest.qWait(30)
    assert n[0] == 1
    q.retry(1)
    assert wait(lambda: q.error(1) == "读取失败，可重试")
    q.retry(1)
    assert wait(lambda: q.image(1) is not None) and not q.error(1)
    q.close()


def test_close_silences_late_results(qapp):
    gate, seen = threading.Event(), []
    q = PictureQueue(lambda k, stop: gate.wait(2) and png())
    q.ready.connect(seen.append)
    q.want([1])
    q.close()
    gate.set()
    QTest.qWait(60)
    assert seen == []


def test_many_threads_decode_at_once(qapp):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(16) as ex:
        got = list(ex.map(lambda _i: decode(png(60, 40), 30, 0).width(), range(800)))
    assert got == [30] * 800


def test_a_turned_photo_fits_the_box_after_the_turn(qapp):
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QImage

    image = QImage(200, 100, QImage.Format_RGB32)
    image.fill(0)
    b = QBuffer()
    b.open(QIODevice.WriteOnly)
    image.save(b, "JPEG")
    raw = bytes(b.data())
    tiff = b"II*\0\x08\0\0\0\x01\0\x12\x01\x03\0\x01\0\0\0\x06\0\0\0\0\0\0\0"
    body = b"Exif\0\0" + tiff
    raw = raw[:2] + b"\xff\xe1" + (len(body) + 2).to_bytes(2, "big") + body + raw[2:]
    got = decode(raw, 50, 0)
    assert (got.width(), got.height()) == (50, 100)


def test_decode_scales_and_bounds():
    assert (decode(png(400, 200), 100, 0).width(), decode(png(400, 200), 0, 50).height()) == (100, 50)
    assert decode(png(40, 20), 400, 400).width() == 40                     # never enlarged
    big = decode(png(300, 300), 0, 0, max_pixels=10_000)
    assert big.width() * big.height() <= 10_000
    with pytest.raises(ComicError):
        decode(png()[:40])


# ---------------------------------------------------------------- reader
SIZES = {}


def pages(n):
    return [PageRef("c", i, str(i)) for i in range(n)]


def read(page, stop):
    return png(*SIZES.get(page.index, (200, 300)))


@pytest.fixture
def reader(qapp):
    SIZES.clear()
    r = ComicReader()
    r.resize(800, 640)
    r.show()
    QApplication.processEvents()
    yield r
    r.shut()
    r.close()
    r.deleteLater()


def test_single_mode_turns_both_ways_and_reports_the_ends(reader):
    reader.open("t", pages(3), read, mode="single")
    c, ends = reader.canvas, []
    c.end_reached.connect(ends.append)
    QTest.keyClick(c, Qt.Key_Left)
    assert (c.current, ends) == (0, [-1]) and reader.notice.text() == "已是第一页"
    for want in (1, 2, 2):
        QTest.keyClick(c, Qt.Key_Right)
        assert c.current == want
    assert ends == [-1, 1] and reader.notice.text() == "已是最后一页" and reader.counter.text() == "3 / 3"
    QTest.keyClick(c, Qt.Key_Home)
    assert c.current == 0
    QTest.keyClick(c, Qt.Key_End)
    assert c.current == 2


def test_right_to_left_swaps_the_arrow_keys_and_the_order(reader):
    reader.open("t", pages(5), read, mode="double", rtl=True)
    c = reader.canvas
    QTest.keyClick(c, Qt.Key_Left)
    assert c.current == 1
    x = {i: r.left() for i, r in c._rects}
    assert x[2] < x[1]
    QTest.keyClick(c, Qt.Key_Right)
    assert c.current == 0


def test_double_mode_spreads(reader):
    reader.open("t", pages(6), read, mode="double")
    c, seen = reader.canvas, []
    for _ in range(4):
        seen.append([i for i, _r in c._rects])
        c.step(1)
    assert seen == [[0], [1, 2], [3, 4], [5]]
    c.step(-1)
    assert [i for i, _r in c._rects] == [3, 4]
    reader.open("t", pages(6), read, start=2, mode="double")
    assert c.current in (1, 2) and [i for i, _r in c._rects] == [1, 2]


def test_strip_tracks_the_page_and_decodes_only_near_it(reader):
    reader.open("t", pages(5000), read, mode="strip")
    c = reader.canvas
    assert wait(lambda: c._queue.image(0) is not None)
    c.goto(2500)
    assert c.current == 2500
    assert wait(lambda: c._queue.image(2500) is not None)
    assert len(c._queue._images) < 20 and c._queue.used() <= 256 << 20
    c.verticalScrollBar().setValue(c.verticalScrollBar().maximum())
    assert c.current == 4999


def test_late_sizes_do_not_move_the_page_being_read(reader):
    SIZES.update({i: (200, 900) for i in range(0, 8)})
    reader.open("t", pages(12), read, start=6, mode="strip")
    c = reader.canvas
    QTest.qWait(50)
    assert wait(lambda: 6 in c._sizes and 5 in c._sizes)
    top = next(r for i, r in c._rects if i == 6).top()
    assert abs(c.verticalScrollBar().value() - top) < 40 and c.current == 6


def test_wide_pages_can_be_scrolled_to_both_edges(reader):
    SIZES[0] = (3000, 300)
    reader.open("t", pages(1), read, mode="single")
    reader.canvas.configure(fit="original")
    assert wait(lambda: reader.canvas._sizes.get(0) == (3000, 300))
    rect = reader.canvas._rects[0][1]
    assert rect.left() >= 0 and reader.canvas.horizontalScrollBar().maximum() >= 2100


def test_a_zoomed_strip_can_be_scrolled_to_its_left_edge(reader):
    reader.open("t", pages(3), read, mode="strip")
    reader.canvas.zoom = 2.0
    assert not reader.fit.isEnabled()
    reader.canvas._redecode()
    assert min(r.left() for _i, r in reader.canvas._rects) == 0
    assert reader.canvas.horizontalScrollBar().maximum() > 600


def test_a_failed_page_retries_on_click_and_the_rest_is_readable(reader):
    bad = [True]

    def flaky(page, stop):
        if page.index == 0 and bad[0]:
            raise ComicError("这页暂时取不到，可重试")
        return png(200, 300)

    reader.open("t", pages(2), flaky, mode="single")
    c = reader.canvas
    assert wait(lambda: c._queue.error(0))
    assert wait(lambda: c._queue.image(1) is not None)
    bad[0] = False
    QTest.mouseClick(c.viewport(), Qt.LeftButton, pos=QPoint(c.viewport().width() // 2, c.viewport().height() // 2))
    assert wait(lambda: c._queue.image(0) is not None) and c.current == 0


def test_progress_is_delayed_and_flushed(reader):
    seen = []
    reader.progress.connect(lambda *a: seen.append(a))
    reader.open("t", pages(4), read, mode="single")
    reader.canvas.step(1)
    assert seen == []
    reader.flush()
    assert seen == [(1, 4, "single", False)]
    reader.canvas.step(1)
    assert wait(lambda: len(seen) == 2, 2000) and seen[1][0] == 2
    reader.canvas.step(1)
    reader.open("u", pages(2), read, mode="single")
    assert seen[-1][0:2] == (3, 4)                          # the old chapter is saved before the new one opens


def test_f_and_escape_and_mode_keys(reader):
    full = []
    reader.fullscreen_requested.connect(full.append)
    reader.open("t", pages(4), read, mode="single")
    QTest.keyClick(reader.canvas, Qt.Key_F)
    assert full == [True] and not reader.bar.isVisible()
    assert reader.handle_escape() and full == [True, False] and reader.bar.isVisible()
    assert not reader.handle_escape()
    QTest.keyClick(reader.canvas, Qt.Key_M)
    assert reader.canvas.mode == "double" and reader.mode.currentData() == "double"


def test_space_scrolls_inside_a_tall_page_before_turning(reader):
    SIZES[0] = (300, 3000)
    reader.open("t", pages(2), read, mode="single")
    reader.canvas.configure(fit="width")
    assert wait(lambda: 0 in reader.canvas._sizes)
    QTest.keyClick(reader.canvas, Qt.Key_Space)
    assert reader.canvas.current == 0 and reader.canvas.verticalScrollBar().value() > 0
    for _ in range(40):
        QTest.keyClick(reader.canvas, Qt.Key_Space)
    assert reader.canvas.current == 1


def test_the_gui_thread_never_waits_for_a_page(reader):
    def slow(page, stop):
        time.sleep(0.4)
        return png(200, 300)

    reader.open("t", pages(50), slow, mode="strip")
    worst = 0.0
    for _ in range(20):
        t = time.perf_counter()
        reader.canvas.step(1)
        worst = max(worst, time.perf_counter() - t)
    assert worst < 0.3


def test_an_empty_chapter_is_harmless(reader):
    reader.open("t", [], read)
    for key in (Qt.Key_Right, Qt.Key_Left, Qt.Key_Home, Qt.Key_End, Qt.Key_Space):
        QTest.keyClick(reader.canvas, key)
    reader.canvas.grab()


# ---------------------------------------------------------------- section
class Online:
    key, title, online = "mangadex", "MangaDex", True

    def __init__(self):
        self.calls, self.fail, self.languages, self.ratings, self.closed = [], None, (), (), False
        self.chapter_list = [Chapter(ID, "第 1 话", "1", "zh", "甲组", 2), Chapter(ID2, "第 2 话", "2", "zh", "甲组", 2),
                             Chapter("3" + ID[1:], "第 3 话", "3", "zh", "乙组", 0, "https://pub.example/3")]

    def _do(self, *call):
        self.calls.append(call)
        if self.fail:
            raise self.fail

    def search(self, query, page, cancel):
        self._do("search", query, page)
        return ComicPage([ComicItem("mangadex", ID, "作品")], page, page < 3, 60) if query != "none" else ComicPage()

    def detail(self, i, cancel):
        self._do("detail", i)
        return ComicDetail(ComicItem("mangadex", i, "作品"), "简介", ("作者",), ("标签",))

    def chapters(self, i, page, cancel):
        self._do("chapters", i, page)
        return ChapterPage(list(self.chapter_list), page, False, 3)

    def pages(self, i, cancel):
        self._do("pages", i)
        return [PageRef(i, 0, "1.png"), PageRef(i, 1, "2.png")]

    def read(self, page, cancel):
        self._do("read", page.index)
        return png(200, 300)

    def cover(self, url, cancel):
        self._do("cover", url)
        return png()

    def close(self):
        self.closed = True


class Webtoon(Online):
    key, title, reading = "webtoon", "WEBTOON", "strip"
    category = "today"

    def search(self, query, page, cancel):
        self._do("search", query, page, self.category)
        return ComicPage([ComicItem("webtoon", f"a/b/{i}", f"作品{i}", "", "驚悚") for i in range(1, 4)], page, page < 2, 6)

    def detail(self, i, cancel):
        self._do("detail", i)
        return ComicDetail(ComicItem("webtoon", i, "作品", "other-cover"))

    def chapters(self, i, page, cancel):
        self._do("chapters", i, page)
        return ChapterPage([Chapter(f"{i}#{n}", f"第 {n} 话", str(n)) for n in (1, 2)], page, False, 2)

    def page_url(self, i):
        return "https://site.example/" + i


class Sched:
    def __init__(self):
        self.specs = []

    def try_add(self, spec):
        self.specs.append(spec)
        return spec


@pytest.fixture
def section(qapp, tmp_path):
    made = []

    def make():
        host = SimpleNamespace(host=SimpleNamespace(
            sched=Sched(), s=SimpleNamespace(out_dir=str(tmp_path / "out"), proxy_for=lambda p: None)))
        s = S.ComicSection(host=host, store=ComicStore(tmp_path / "db"), online=Online(), webtoon=Webtoon())
        s.resize(1000, 700)
        s.show()
        made.append(s)
        s.on_enter()
        assert wait(lambda: s._worker is None)
        return s

    yield make
    for s in made:
        s.shutdown()
        s.close()
        s.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def online(s, query="x"):
    s.where._buttons["online"].click()
    assert wait(lambda: s._worker is None)
    s.search.setText(query)
    s.search_button.click()
    assert wait(lambda: s._worker is None)


def opened(s):
    online(s)
    s._open_item(s.grid.item(0).data(S._DATA))
    assert wait(lambda: s._worker is None)


def test_nothing_is_asked_before_the_section_is_entered(qapp, tmp_path):
    s = S.ComicSection(host=SimpleNamespace(), store=ComicStore(tmp_path), online=Online(), webtoon=Webtoon())
    QTest.qWait(30)
    assert s.online.calls == [] and s.webtoon.calls == []
    s.shutdown()
    s.deleteLater()


def test_entering_shows_a_catalogue_at_once(section):
    s = section()
    assert s.where.current == "webtoon" and s.grid.count() == 3 and s.body.currentWidget() is s.grid
    assert s.webtoon.calls == [("search", "", 1, "today")] and s.online.calls == []


def click(s, n=0):
    QTest.mouseClick(s.grid.viewport(), Qt.LeftButton, pos=s.grid.visualItemRect(s.grid.item(n)).center())


def test_one_click_on_a_cover_opens_the_reader_at_the_first_chapter(section):
    s = section()
    click(s)
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    assert s._chapter.id == "a/b/1#1" and s.reader.canvas.mode == "strip" and s.reader.credit.text() == "WEBTOON"
    assert s.store.on_shelf("webtoon", "a/b/1")


def test_a_double_click_opens_it_once(section):
    s = section()
    at = s.grid.visualItemRect(s.grid.item(0)).center()
    QTest.mouseClick(s.grid.viewport(), Qt.LeftButton, pos=at)
    QTest.mouseDClick(s.grid.viewport(), Qt.LeftButton, pos=at)
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    assert sum(c[0] == "detail" for c in s.webtoon.calls) == 1


def test_a_click_later_goes_on_where_the_user_stopped(section):
    s = section()
    s.store.save_progress("webtoon", "a/b/1", "a/b/1#2", "第 2 话", 1, 2, "single", False)
    click(s)
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    assert s._chapter.id == "a/b/1#2" and s.reader.canvas.current == 1 and s.reader.canvas.mode == "single"


def test_going_back_before_it_opened_does_not_pull_the_user_into_the_reader(section):
    s, gate = section(), threading.Event()
    real = s.webtoon.detail
    s.webtoon.detail = lambda i, c: gate.wait(3) and real(i, c)
    click(s)
    s._back_to_browse()
    gate.set()
    QTest.qWait(80)
    assert s.stack.currentIndex() == 0


def test_a_work_that_cannot_be_read_here_says_so_in_the_chapter_list(section):
    s = section()
    s.online.chapter_list = [Chapter(ID, "第 1 话", "1", "zh", "", 0, "https://pub.example")]
    online(s)
    click(s)
    assert wait(lambda: s._worker is None)
    assert s.stack.currentIndex() == 1 and "原站" in s.detail_state.label.text()


def test_a_failed_open_offers_retry_and_then_opens(section):
    s = section()
    s.webtoon.fail = ComicError("网络连接失败，可检查网络或代理后重试")
    click(s)
    assert wait(lambda: s._worker is None) and s.detail_state.button.isVisible()
    s.webtoon.fail = None
    s.detail_state.button.click()
    assert wait(lambda: s.stack.currentWidget() is s.reader)


def test_each_tab_keeps_its_page_and_the_last_tab_comes_back(section):
    s = section()
    s.pager.next.click()
    assert wait(lambda: s._worker is None) and s.pager.page == 2
    s.where._buttons["online"].click()
    assert wait(lambda: s._worker is None)
    n = len(s.webtoon.calls)
    s.where._buttons["webtoon"].click()
    assert s.pager.page == 2 and s.grid.count() == 3 and len(s.webtoon.calls) == n
    s.where._buttons["online"].click()
    t = section()
    assert t.where.current == "online" and t.grid.count() == 1 and t.webtoon.calls == []


def test_a_category_starts_over(section):
    s = section()
    s.search.setText("字")
    s.category.setCurrentIndex(s.category.findData("complete"))
    s.category.activated.emit(0)
    assert wait(lambda: s._worker is None) and s.webtoon.calls[-1] == ("search", "", 1, "complete")


def test_an_offline_start_is_explained_and_retried(section, monkeypatch):
    s = section()
    s._pages.clear()
    s.webtoon.fail = ComicError("网络连接失败，可检查网络或代理后重试")
    s._load_page(1)
    assert wait(lambda: s._worker is None) and s.state.button.isVisible() and "网络" in s.state.label.text()
    s.webtoon.fail = None
    s.state.button.click()
    assert wait(lambda: s._worker is None) and s.grid.count() == 3


def test_downloads_are_offered_only_where_they_work(section):
    s = section()
    s._open_item(ComicItem("webtoon", "a/b/1", "x"))
    assert wait(lambda: s._worker is None) and not s.download_button.isVisible()
    s._open_item(ComicItem("mangadex", ID, "x"))
    assert wait(lambda: s._worker is None) and s.download_button.isVisible()


def test_the_cover_of_the_list_is_kept(section):
    s = section()
    s._open_item(ComicItem("webtoon", "a/b/1", "x", "list-cover"))
    assert wait(lambda: s._worker is None) and s._item.cover == "list-cover"


def test_reading_past_the_end_twice_opens_the_next_chapter(section):
    from cozone.gui.studio import comic_reader as reader_module

    s = section()
    opened(s)
    s.read_button.click()
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    s.reader.canvas.goto(1)
    s.reader.canvas.step(1)
    assert "再翻一次" in s.reader.notice.text() and s._chapter.id == ID
    s.reader.canvas.step(1)                                             # the same spin of the wheel
    assert s._chapter.id == ID and s._worker is None
    QTest.qWait(int(reader_module.END_AGAIN_S[0] * 1000) + 60)
    s.reader.canvas.step(1)
    assert wait(lambda: s._chapter.id == ID2)


def test_a_local_folder_reads_and_resumes_after_a_restart(section, tmp_path):
    folder = tmp_path / "书"
    folder.mkdir()
    for i in range(5):
        (folder / f"{i}.png").write_bytes(png(200, 300))
    s = section()
    s.add_local([str(folder)])
    assert wait(lambda: s._worker is None) and s.list.count() == 1
    s.read_button.click()
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    s.reader.canvas.step(1)
    s.reader.canvas.step(1)
    s.shutdown()
    t = section()
    t.where._buttons["shelf"].click()
    assert t.grid.count() == 1 and "3/5" in t.grid.item(0).text()
    t._open_item(t.grid.item(0).data(S._DATA))
    assert wait(lambda: t._worker is None) and t.read_button.text().startswith("继续")
    t.read_button.click()
    assert wait(lambda: t.stack.currentWidget() is t.reader) and t.reader.canvas.current == 2
    assert t.online.calls == []


def test_search_errors_offer_retry_and_empty_results_say_so(section):
    s = section()
    s.online.fail = ComicError("MangaDex 暂时不可用（503），可稍后重试")
    online(s)
    assert s.state.label.text() == "MangaDex 暂时不可用（503），可稍后重试" and s.state.button.isVisible()
    s.online.fail = None
    s.state.button.click()
    assert wait(lambda: s._worker is None) and s.grid.count() == 1 and not s.state.isVisible()
    online(s, "none")
    assert s.empty.title_lbl.text() == "没有找到"


def test_paging_keeps_the_searched_words_not_the_typed_ones(section):
    s = section()
    online(s, "第一个")
    s.search.setText("改了但没搜")
    s.pager.next.click()
    assert wait(lambda: s._worker is None) and s.online.calls[-1] == ("search", "第一个", 2)


def test_a_newer_search_wins_over_a_slow_older_one(section):
    s, gate = section(), threading.Event()
    s.where._buttons["online"].click()
    assert wait(lambda: s._worker is None)
    real = s.online.search

    def slow(q, p, c):
        if q == "old":
            gate.wait(3)
        return real(q, p, c)

    s.online.search = slow
    s.where._buttons["online"].click()
    s.search.setText("old")
    s._search(1)
    s.search.setText("none")
    s._search(1)
    assert wait(lambda: s._worker is None)
    gate.set()
    QTest.qWait(50)
    assert s.empty.title_lbl.text() == "没有找到" and s.body.currentWidget() is s.empty


def test_filters_are_remembered_and_adult_is_off_by_default(section):
    s = section()
    assert s.online.ratings == ("safe", "suggestive") and s.online.languages == ("zh", "zh-hk", "en")
    s.rating.setCurrentIndex(1)
    s.rating.activated.emit(1)
    s.language.setCurrentIndex(2)
    s.language.activated.emit(2)
    t = section()
    assert t.online.ratings == ("safe", "suggestive", "erotica", "pornographic") and t.online.languages == ("zh",)


def test_reading_online_credits_the_group_and_steps_chapters(section):
    s = section()
    opened(s)
    s.read_button.click()
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    assert s.reader.credit.text() == "MangaDex · 甲组" and s.reader.next_chapter.isEnabled()
    assert not s.reader.prev_chapter.isEnabled()
    s.reader.next_chapter.click()
    assert wait(lambda: s._chapter.id == ID2)
    assert not s.reader.next_chapter.isEnabled()                 # the third is external
    assert s.store.progress("mangadex", ID) is not None


def test_a_chapter_that_fails_to_open_leaves_the_old_one_readable_also_in_fullscreen(section):
    s = section()
    opened(s)
    s.read_button.click()
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    s.reader.toggle_fullscreen()
    s.online.fail = ComicError("网络连接失败，可检查网络或代理后重试")
    s._step_chapter(1)
    assert wait(lambda: s._worker is None)
    assert s.stack.currentWidget() is s.reader and s._chapter.id == ID and s.reader.state.isVisible()
    s.online.fail = None
    s.reader.state.button.click()
    assert wait(lambda: s._chapter.id == ID2) and not s.reader.state.isVisible()


def test_pages_turned_while_the_next_chapter_loads_belong_to_the_old_one(section):
    s, gate, saved = section(), threading.Event(), []
    opened(s)
    s.read_button.click()
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    real = s.online.pages
    s.online.pages = lambda i, c: gate.wait(3) and real(i, c)
    s.store.save_progress = lambda *a: saved.append(a)
    s._step_chapter(1)
    s.reader.canvas.step(1)
    gate.set()
    assert wait(lambda: s._chapter.id == ID2)
    assert [(a[2], a[4]) for a in saved] == [(ID, 1)]


def test_a_long_title_never_hides_how_far_the_user_read(section):
    s = section()
    text = s._label(ComicItem("local", "x", "很长" * 60, "", "第 12 话  5/20"))
    assert text.splitlines()[1] == "第 12 话  5/20" and text.splitlines()[0].endswith("…")


def test_the_next_chapter_prefers_the_same_group_and_language(section):
    s = section()
    s._chapters = [Chapter("a", "1", "1", "zh", "甲"), Chapter("b", "1", "1", "en", "X"), Chapter("c", "2", "2", "en", "X"),
                   Chapter("d", "2", "2", "zh", "乙"), Chapter("e", "2", "2", "zh", "甲")]
    assert s._neighbour(0, 1).id == "e" and s._neighbour(1, 1).id == "c" and s._neighbour(4, -1).id == "a"
    assert s._neighbour(0, -1) is None and s._neighbour(-1, 1) is None


def test_an_external_chapter_opens_the_browser_and_never_the_reader(section, monkeypatch):
    urls = []
    monkeypatch.setattr(S.QDesktopServices, "openUrl", lambda u: urls.append(u.toString()))
    s = section()
    opened(s)
    s._open_chapter(s.online.chapter_list[2])
    assert urls == ["https://pub.example/3"] and s.stack.currentIndex() == 1
    assert not any(c[0] == "pages" for c in s.online.calls)


def test_downloaded_chapters_read_without_the_network(section, tmp_path):
    s = section()
    s.store.add_download(Download(ID, ID, "第 1 话", 2, str(tmp_path / "out")))
    folder = D.folder(str(tmp_path / "out"), ID)
    folder.mkdir(parents=True)
    (folder / "0001.png").write_bytes(png(200, 300))
    s.online.fail = ComicError("网络连接失败，可检查网络或代理后重试")
    s._open_item(ComicItem("mangadex", ID, "作品"))
    assert wait(lambda: s._worker is None) and s.list.count() == 1 and "已下载 1/2 页" in s.list.item(0).text()
    assert s.detail_state.button.isVisible()
    (folder / "0002.png").write_bytes(png(200, 300))
    s.refresh_button.click()
    assert "已下载" in s.list.item(0).text() and "/" not in s.list.item(0).text()
    s.online.calls.clear()
    s._open_chapter(s.list.item(0).data(S._DATA))
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    assert wait(lambda: s.reader.canvas._queue.image(0) is not None)
    assert s.online.calls == [] and s.store.progress("mangadex", ID).chapter == ID if s.reader.flush() is None else False


def test_download_queues_selected_chapters_and_says_what_happened(section):
    s = section()
    opened(s)
    s.download_button.click()
    assert s.detail_state.label.text() == "先在列表里选中要下载的章节"
    s.list.selectAll()
    s.download_button.click()
    assert s.detail_state.label.text() == "已加入下载 2 话，1 话只能在原站看"
    assert [x.url for x in s._host.host.sched.specs] == [D.chapter_link(ID), D.chapter_link(ID2)]
    assert s.store.on_shelf("mangadex", ID)


def test_more_than_fifty_chapters_need_a_yes(section, monkeypatch):
    s = section()
    s.online.chapter_list = [Chapter(f"{i:08d}" + ID[8:], str(i), str(i), "zh", "", 2) for i in range(51)]
    opened(s)
    s.list.selectAll()
    asked = []
    monkeypatch.setattr(s, "_confirm", lambda n: asked.append(n) or False)
    s.download_button.click()
    assert asked == [51] and s._host.host.sched.specs == []


def test_escape_walks_back_reader_detail_list(section):
    s = section()
    opened(s)
    s.read_button.click()
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    full = []
    s.window_fullscreen_requested.connect(full.append)
    s.reader.toggle_fullscreen()
    assert s.handle_escape() and full == [True, False] and s.stack.currentWidget() is s.reader
    assert s.handle_escape() and s.stack.currentIndex() == 1
    assert s.handle_escape() and s.stack.currentIndex() == 0
    assert not s.handle_escape()


def test_leaving_saves_and_leaves_fullscreen(section):
    s = section()
    opened(s)
    s.read_button.click()
    assert wait(lambda: s.stack.currentWidget() is s.reader)
    s.reader.toggle_fullscreen()
    s.reader.canvas.step(1)
    full = []
    s.window_fullscreen_requested.connect(full.append)
    s.on_leave()
    assert full == [False] and s.store.progress("mangadex", ID).page == 1


def test_shutdown_is_idempotent_and_stops_the_source(section):
    s = section()
    opened(s)
    s.shutdown()
    s.shutdown()
    assert s.online.closed and s._worker is None


def test_a_missing_folder_is_explained(section, tmp_path):
    s = section()
    s.add_local([str(tmp_path / "gone")])
    assert wait(lambda: s._worker is None)
    assert s.detail_state.label.text() == "找不到这部漫画，可能被移动了" and s.detail_state.button.isVisible()


def test_every_control_has_a_name(section):
    from PySide6.QtWidgets import QAbstractButton, QComboBox, QLineEdit

    s = section()
    for w in s.findChildren(QAbstractButton) + s.findChildren(QComboBox) + s.findChildren(QLineEdit):
        if w.parent() and not w.objectName().startswith("qt_"):
            assert w.accessibleName() or w.text() if not isinstance(w, QComboBox) else w.accessibleName(), w


def test_mount_uses_the_studio_settings(qapp, tmp_path, monkeypatch):
    from cozone.core import settings

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    studio = SimpleNamespace(host=SimpleNamespace(s=SimpleNamespace(proxy_for=lambda p: f"http://127.0.0.1:1/{p}")))
    s = S.mount_comic_section(SimpleNamespace(_studio=studio))
    assert s._proxy() == "http://127.0.0.1:1/sites" and s.store.path == tmp_path / "comic_state.db"
    s.shutdown()
    s.deleteLater()

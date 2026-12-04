"""B5 — tests of cozone/gui/studio/db_detail_page.py (DbDetailPage, the 七要素详情页).

The client is a local duck-type stub (no B3 import, no network): the page is exercised against
in-memory dataclasses/dicts exactly of the frozen stub interface (Review/Magnet/RelatedList/detail
rich fields).  Covers and gallery images are ``file://`` URLs of local PNGs — the page's cover
fetcher reads them without any network.  All asserts target the frozen contract: block presence
and order, 发布日期 rendering, magnet clipboard copy, gallery click → in-memory big view, review
paging (加载更多), the empty/error/UNAUTHENTICATED states and the request_play/review_action/
request_preview signals.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import pytest
from PySide6.QtCore import QDateTime, Qt, QUrl
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QWidget

from cozone.gui.studio.db_detail_page import (
    DbDetailPage,
    REVIEW_PAGE_SIZE,
    STATUS_WANT_WATCH,
    STATUS_WATCHED,
)
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio import db_detail_sections as parts
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp(request):
    """The repo's shared offscreen QApplication (tests/qt_helpers.qapp, bootstrapped by conftest)."""
    return qt_helpers.qapp(request)


# ── duck-type stub data (the frozen B3 seam — no B3 imports) ───────────────
@dataclass
class Review:
    username: str = "用户甲"
    content: str = "很不错的作品。"
    score: int = 4
    likes_count: int = 12
    created_at: object = 1700000000          # unix seconds (JavDB v4)
    status_title: str = "已看"


@dataclass
class Magnet:
    name: str = "FANZA-301-C.mp4"
    hash: str = "abc123"
    size: float = 1500.0                      # MiB
    cnsub: bool = True
    hd: bool = True
    files_count: int = 3
    created_at: str = "2023-07-01"
    magnet_uri: str = "magnet:?xt=urn:btih:ABC123&dn=test"
    pikpak_url: str | None = None             # optional rich field, tolerated


@dataclass
class RelatedList:
    id: int = 1
    name: str = "精选清单"
    movies_count: int = 24
    views_count: int = 1024


@dataclass
class RMovie:
    id: int = 1
    number: str = "FANZA-302"
    title: str = "相关作品"
    thumb_url: str = ""


class UnauthError(Exception):
    """Shaped like core.javdb_api.JavdbApiError(state=UNAUTHENTICATED)."""

    state = "UNAUTHENTICATED"


class StubClient:
    """Duck-type B3 client: records every call (with timestamps, thread-safe)."""

    def __init__(self, detail=None, reviews=None, magnets=None, lists=None,
                 detail_error=None, reviews_error=None, magnets_error=None,
                 lists_error=None, detail_delay: float = 0.0):
        self.detail = detail
        self.reviews = reviews if isinstance(reviews, dict) else (
            {1: list(reviews)} if isinstance(reviews, list) else {})
        self.magnets = magnets
        self.lists = lists
        self.detail_error = detail_error
        self.reviews_error = reviews_error
        self.magnets_error = magnets_error
        self.lists_error = lists_error
        self.detail_delay = detail_delay
        self.review_calls: list[tuple] = []
        self.calls: list[tuple] = []          # (name, t_start, t_end)
        self._lock = threading.Lock()

    # ── seam: exactly what DbDetailPage calls ──
    def movie_detail(self, movie_id):
        t0 = time.perf_counter()
        if self.detail_delay:
            time.sleep(self.detail_delay)
        with self._lock:
            self.calls.append(("detail", t0, time.perf_counter()))
        if self.detail_error is not None:
            raise self.detail_error
        return self.detail

    def movie_reviews(self, movie_id, page=1, limit=20):
        t0 = time.perf_counter()
        if self.reviews_error is not None:
            with self._lock:
                self.calls.append(("reviews", t0, time.perf_counter()))
                self.review_calls.append((movie_id, page, limit))
            raise self.reviews_error
        res = list(self.reviews.get(page, []))
        with self._lock:
            self.calls.append(("reviews", t0, time.perf_counter()))
            self.review_calls.append((movie_id, page, limit))
        return res

    def movie_magnets(self, movie_id):
        t0 = time.perf_counter()
        with self._lock:
            self.calls.append(("magnets", t0, time.perf_counter()))
        if self.magnets_error is not None:
            raise self.magnets_error
        return list(self.magnets or [])

    def related_lists(self, movie_id):
        t0 = time.perf_counter()
        with self._lock:
            self.calls.append(("lists", t0, time.perf_counter()))
        if self.lists_error is not None:
            raise self.lists_error
        return list(self.lists or [])


def make_detail(**over) -> dict:
    d = {
        "id": "m-001",
        "number": "FANZA-301",
        "number_letter": "FANZA-301",
        "title": "深夜档特别篇",
        "cover_url": "",
        "preview_video_url": "",
        "release_date": "2023-06-14",
        "duration": 128,
        "score": 4.6,
        "summary": "一段简介文字。",
        "can_play": True,
        "director_name": "导演甲",
        "maker_name": "片商乙",
        "series_name": "系列丙",
        "tags": ["标签一", "标签二", "标签三"],
        "actors": ["演员A", "演员B"],
        "preview_images": [],
        "related": [],
        "actor_movies": [],
    }
    d.update(over)
    return d


def _reviews(n: int, tag: str = "用户") -> list[Review]:
    return [
        Review(username=f"{tag}{i:02d}", content=f"第 {i} 条评论内容。",
                score=(i % 5) + 1, likes_count=i, created_at=1700000000 + i * 3600,
                status_title="已看" if i % 2 else "想看")
        for i in range(n)
    ]


def pump(qapp, cond, timeout: float = 12.0) -> bool:
    """Drive the event loop (queued FnWorker.done deliveries) until ``cond`` is true."""
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return cond()


@pytest.fixture
def png_urls(tmp_path):
    """Three local PNGs as file:// URLs — the cover fetcher reads them with zero network."""
    urls = []
    for i, rgb in enumerate(("#7aa2f7", "#bb9af7", "#9ece6a")):
        p = tmp_path / f"img{i}.png"
        img = QImage(64, 44, QImage.Format_RGB32)
        img.fill(QColor(rgb))
        assert img.save(str(p))
        urls.append(QUrl.fromLocalFile(str(p)).toString())
    return urls


@pytest.fixture
def page_factory(qapp):
    made = []

    def _make(client, movie_id="m-001") -> DbDetailPage:
        pg = DbDetailPage(client, movie_id)
        pg.resize(1080, 900)
        pg.show()
        qapp.processEvents()
        made.append(pg)
        return pg

    yield _make
    for pg in made:
        try:
            pg.shutdown()
        except Exception:
            pass
        try:
            pg.close()
            pg.deleteLater()
        except Exception:
            pass
    qapp.processEvents()


@pytest.fixture(autouse=True)
def fold_defaults():
    parts.FOLD_STATE.clear()
    yield
    parts.FOLD_STATE.clear()


def load_content(qapp, page_factory, client, movie_id="m-001", unfold=("meta", "reviews", "lists", "related")):
    """The loaded page; the lazily loaded sections are unfolded unless the test is about folding."""
    page = page_factory(client, movie_id)
    assert pump(qapp, lambda: page.state == "content"), f"state={page.state}"
    for key in unfold:
        page.set_section_expanded(key, True, animate=False)
    qapp.processEvents()
    return page


# ── structure / states ─────────────────────────────────────────────────────
def test_initial_skeleton_state(qapp, page_factory):
    client = StubClient(detail=make_detail(), detail_delay=0.5)
    page = page_factory(client)
    qapp.processEvents()
    assert page.state == "loading"
    assert page.findChild(QWidget, "dbDetailSkeleton") is not None
    assert page._stack.currentIndex() == 0
    assert pump(qapp, lambda: page.state == "content")
    assert page._stack.currentIndex() == 2


def test_section_order_matches_blueprint(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    names = []
    for i in range(page._content_layout.count()):
        w = page._content_layout.itemAt(i).widget()
        if w is not None:
            names.append(w.objectName())
    assert names == list(DbDetailPage._SECTION_ORDER)


def test_all_sections_present(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    for name in DbDetailPage._SECTION_ORDER:
        assert page.findChild(QWidget, name) is not None, name


def test_objectnames_all_dbdetail_family(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    names = {w.objectName() for w in page.findChildren(QWidget) if w.objectName()}
    assert names, "no objectNames found"
    # qt_scrollarea_viewport / *_hcontainer / *_vcontainer are Qt's own internal names
    mine = {n for n in names if not n.startswith("qt_")}
    # PillSegment (the reused Studio widget of the magnet filter) brings its own names
    reused = {"studioSegmentBox", "seg_all", "seg_cnsub", "seg_hd"}
    bad = [n for n in mine - reused if not n.startswith("dbDetail")]
    assert not bad, bad


def test_qss_stylesheet_applied(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    qss = page.styleSheet()
    assert "dbDetailHeader" in qss and "background-color" in qss


def test_theme_change_reapplies(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    studio_theme.theme_changed.emit(studio_theme.name if hasattr(studio_theme, "name") else "obsidian")
    qapp.processEvents()
    assert "dbDetailHeader" in page.styleSheet()


def test_shutdown_clears_workers(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    assert pump(qapp, lambda: page._workers == [])
    page.shutdown()
    assert page._closed is True
    qapp.processEvents()  # no crash afterwards


# ── ② metadata ─────────────────────────────────────────────────────────────
def test_metadata_renders_all_fields(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    assert page.findChild(QLabel, "dbDetailNumber").text() == "FANZA-301"
    assert page.findChild(QLabel, "dbDetailTitle").text() == "深夜档特别篇"
    assert page.findChild(QLabel, "dbDetailRelease").text() == "2023-06-14"
    assert page.findChild(QLabel, "dbDetailDuration").text() == "128 分钟"
    assert page.findChild(QLabel, "dbDetailScore").text() == "4.6"
    assert page.findChild(QLabel, "dbDetailDirector").text() == "导演甲"
    assert page.findChild(QLabel, "dbDetailMaker").text() == "片商乙"
    assert page.findChild(QLabel, "dbDetailSeries").text() == "系列丙"
    assert page.findChild(QLabel, "dbDetailActors").text() == "演员A、演员B"
    assert page.findChild(QLabel, "dbDetailSummary").text() == "一段简介文字。"
    tags = page.findChildren(QLabel, "dbDetailTag")
    assert [t.text() for t in tags] == ["标签一", "标签二", "标签三"]


def test_release_date_rendered_and_visible(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    lbl = page.findChild(QLabel, "dbDetailRelease")
    assert lbl.text() == "2023-06-14"
    assert lbl.isVisible()


def test_missing_fields_degrade_gracefully(qapp, page_factory):
    d = make_detail(release_date=None, duration=None, score=None,
                    director_name="", maker_name=None, series_name="",
                    tags=[], actors=[], summary="")
    page = load_content(qapp, page_factory, StubClient(detail=d))
    assert page.state == "content"
    assert page.findChild(QLabel, "dbDetailRelease").text() == ""
    assert not page.findChild(QLabel, "dbDetailRelease").isVisible()
    assert not page.findChild(QLabel, "dbDetailDuration").isVisible()
    assert not page.findChild(QLabel, "dbDetailDirector").isVisible()
    assert not page.findChild(QLabel, "dbDetailMaker").isVisible()
    assert not page.findChild(QLabel, "dbDetailSeries").isVisible()
    assert not page.findChild(QLabel, "dbDetailActors").isVisible()
    assert not page.findChild(QLabel, "dbDetailSummary").isVisible()
    assert not page._tags_row.isVisible()


def test_minimal_detail_renders(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail={"number": "X-1", "title": "T"}))
    assert page.state == "content"
    assert page.findChild(QLabel, "dbDetailNumber").text() == "X-1"
    assert page.findChild(QLabel, "dbDetailTitle").text() == "T"
    assert not page.findChild(QWidget, "dbDetailGallery").isVisible()
    assert not page.findChild(QPushButton, "dbDetailPreviewBtn").isVisible()


def test_tags_actors_accept_dict_shapes(qapp, page_factory):
    d = make_detail(tags=[{"name": "标签A"}, {"name": "标签B"}], actors=[{"name": "演员甲"}])
    page = load_content(qapp, page_factory, StubClient(detail=d))
    assert [t.text() for t in page.findChildren(QLabel, "dbDetailTag")] == ["标签A", "标签B"]
    assert page.findChild(QLabel, "dbDetailActors").text() == "演员甲"


def test_detail_accepts_attr_object_shape(qapp, page_factory):
    """The seam is duck-typed: B3 may hand a dict *or* an attr object — both render."""
    from types import SimpleNamespace

    d = SimpleNamespace(
        number="FANZA-777", number_letter="FANZA-777", title="属性对象详情",
        cover_url="", preview_video_url="", release_date="2024-01-02", duration=90,
        score=3.5, summary="属性对象简介。", can_play=True,
        director_name="导演乙", maker_name="片商丙", series_name="系列丁",
        tags=["属标一"], actors=["属演员"], preview_images=[], related=[], actor_movies=[],
    )
    page = load_content(qapp, page_factory, StubClient(detail=d))
    assert page.findChild(QLabel, "dbDetailRelease").text() == "2024-01-02"
    assert page.findChild(QLabel, "dbDetailNumber").text() == "FANZA-777"
    assert page.findChild(QLabel, "dbDetailTitle").text() == "属性对象详情"
    assert page.findChild(QLabel, "dbDetailSummary").text() == "属性对象简介。"


# ── ③ actions / signals ────────────────────────────────────────────────────
def test_request_play_signal(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    plays: list = []
    page.request_play.connect(lambda mid: plays.append(mid))
    QTest.mouseClick(page.findChild(QPushButton, "dbDetailPlayBtn"), Qt.LeftButton)
    assert plays == ["m-001"]


def test_movie_id_passthrough(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()), movie_id=12345)
    plays: list = []
    page.request_play.connect(lambda mid: plays.append(mid))
    QTest.mouseClick(page.findChild(QPushButton, "dbDetailPlayBtn"), Qt.LeftButton)
    assert plays == [12345] and isinstance(plays[0], int)


def test_review_action_want_signal(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    got: list = []
    page.review_action.connect(lambda mid, status: got.append((mid, status)))
    QTest.mouseClick(page.findChild(QPushButton, "dbDetailWantBtn"), Qt.LeftButton)
    assert got == [("m-001", STATUS_WANT_WATCH)]


def test_review_action_watched_signal(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    got: list = []
    page.review_action.connect(lambda mid, status: got.append((mid, status)))
    QTest.mouseClick(page.findChild(QPushButton, "dbDetailWatchedBtn"), Qt.LeftButton)
    assert got == [("m-001", STATUS_WATCHED)]


def test_play_disabled_when_cannot_play(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(can_play=False)))
    assert not page.findChild(QPushButton, "dbDetailPlayBtn").isEnabled()


# ── ④ gallery / ① cover / ⑤ preview ───────────────────────────────────────
def test_header_cover_loaded(qapp, page_factory, png_urls):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(cover_url=png_urls[0])))
    assert pump(qapp, lambda: page._cover_label.pixmap() is not None
                and not page._cover_label.pixmap().isNull())
    assert page._cover_label.pixmap().width() > 0


def test_gallery_thumbs_render(qapp, page_factory, png_urls):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(preview_images=png_urls)))
    thumbs = page.findChildren(QLabel, "dbDetailThumb")
    assert len(thumbs) == 3
    assert page.findChild(QWidget, "dbDetailGallery").isVisible()
    assert pump(qapp, lambda: all(
        (t.pixmap() is not None and not t.pixmap().isNull()) for t in thumbs))


def test_gallery_hidden_without_images(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    assert not page.findChild(QWidget, "dbDetailGallery").isVisible()
    assert page.findChildren(QLabel, "dbDetailThumb") == []


def test_gallery_click_opens_big_viewer(qapp, page_factory, png_urls):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(preview_images=png_urls)))
    thumbs = page.findChildren(QLabel, "dbDetailThumb")
    assert pump(qapp, lambda: all(not t.pixmap().isNull() for t in thumbs))
    QTest.mouseClick(thumbs[1], Qt.LeftButton)
    assert pump(qapp, page._gallery_open)
    assert page._gallery.current_url == png_urls[1]           # clicked the 2nd preview image


def test_preview_entry_signal(qapp, page_factory):
    page = load_content(
        qapp, page_factory,
        StubClient(detail=make_detail(preview_video_url="https://v.example/pv.mp4")))
    btn = page.findChild(QPushButton, "dbDetailPreviewBtn")
    assert btn.isVisible()
    got: list = []
    page.request_preview.connect(lambda url: got.append(url))
    QTest.mouseClick(btn, Qt.LeftButton)
    assert got == ["https://v.example/pv.mp4"]


def test_preview_hidden_without_url(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    assert not page.findChild(QPushButton, "dbDetailPreviewBtn").isVisible()


# ── ⑥ reviews ──────────────────────────────────────────────────────────────
def test_reviews_render_rows(qapp, page_factory):
    rv = [Review(username="用户甲", content="第一条内容。", score=4, likes_count=12,
                 created_at=1700000000, status_title="已看")]
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), reviews=rv))
    assert pump(qapp, lambda: page.findChildren(QFrame, "dbDetailReviewItem"))
    rows = page.findChildren(QFrame, "dbDetailReviewItem")
    assert len(rows) == 1
    assert page.findChild(QLabel, "dbDetailReviewUser").text() == "用户甲"
    assert page.findChild(QLabel, "dbDetailReviewStars").text() == "★★★★☆"
    assert page.findChild(QLabel, "dbDetailReviewBody").text() == "第一条内容。"
    assert page.findChild(QLabel, "dbDetailReviewLikes").text() == "👍 12"
    assert page.findChild(QLabel, "dbDetailChip").text() == "已看"


def test_review_time_unix_seconds(qapp, page_factory):
    rv = [Review(created_at=1700000000)]
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), reviews=rv))
    assert pump(qapp, lambda: page.findChild(QLabel, "dbDetailReviewTime") is not None)
    expected = QDateTime.fromSecsSinceEpoch(1700000000).toString("yyyy-MM-dd")
    assert page.findChild(QLabel, "dbDetailReviewTime").text() == expected


def test_reviews_load_more_pages(qapp, page_factory):
    client = StubClient(detail=make_detail(), reviews={1: _reviews(20), 2: _reviews(5, "后来")})
    page = load_content(qapp, page_factory, client)
    assert pump(qapp, lambda: len(page.findChildren(QFrame, "dbDetailReviewItem")) == 20)
    more = page.findChild(QPushButton, "dbDetailMoreBtn")
    assert more.isVisible()
    QTest.mouseClick(more, Qt.LeftButton)
    assert pump(qapp, lambda: len(page.findChildren(QFrame, "dbDetailReviewItem")) == 25)
    assert client.review_calls == [("m-001", 1, REVIEW_PAGE_SIZE), ("m-001", 2, REVIEW_PAGE_SIZE)]
    assert not page.findChild(QPushButton, "dbDetailMoreBtn").isVisible()


def test_reviews_short_page_hides_more(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), reviews=_reviews(5)))
    assert pump(qapp, lambda: len(page.findChildren(QFrame, "dbDetailReviewItem")) == 5)
    assert not page.findChild(QPushButton, "dbDetailMoreBtn").isVisible()


def test_reviews_empty_state(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), reviews=[]))
    assert pump(qapp, lambda: not page._workers)
    assert page.findChild(QLabel, "dbDetailReviewsMsg").isVisible()
    assert page.findChild(QLabel, "dbDetailReviewsMsg").text() == "暂无评论"


def test_reviews_inline_error(qapp, page_factory):
    client = StubClient(detail=make_detail(), reviews_error=RuntimeError("评论区炸了"))
    page = load_content(qapp, page_factory, client)
    assert page.state == "content"
    assert pump(qapp, lambda: "评论加载失败" in page.findChild(QLabel, "dbDetailReviewsMsg").text())
    assert page.findChild(QLabel, "dbDetailReviewsMsg").isVisible()
    # the way out of the error: 重试 asks again
    assert page._reviews_retry.isVisible() and page._reviews_retry.text() == "重试"
    client.reviews_error, client.reviews = None, {1: _reviews(2)}
    page._reviews_retry.click()
    assert pump(qapp, lambda: len(page.findChildren(QFrame, "dbDetailReviewItem")) == 2)


# ── ⑦ magnets ─────────────────────────────────────────────────────────────
def test_magnets_render_fields(qapp, page_factory):
    magnets = [Magnet(), Magnet(name="FANZA-301-4K", size=500.0, files_count=1,
                                created_at="2023-08-09", cnsub=False, hd=False,
                                magnet_uri="magnet:?xt=urn:btih:DEF456")]
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), magnets=magnets))
    assert pump(qapp, lambda: page.findChildren(QFrame, "dbDetailMagnetItem"))
    rows = page.findChildren(QFrame, "dbDetailMagnetItem")
    assert len(rows) == 2
    metas = page.findChildren(QLabel, "dbDetailMagnetMeta")
    assert any("1.46 GB" in m.text() for m in metas)
    assert any("500 MB" in m.text() for m in metas)
    assert any("3 个文件" in m.text() for m in metas)
    assert any("2023-07-01" in m.text() for m in metas)
    names = page.findChildren(QLabel, "dbDetailMagnetName")
    assert {n.text() for n in names} == {"FANZA-301-C.mp4", "FANZA-301-4K"}


def test_magnet_badges(qapp, page_factory):
    magnets = [Magnet(cnsub=True, hd=True), Magnet(cnsub=False, hd=False)]
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), magnets=magnets))
    assert pump(qapp, lambda: page.findChildren(QFrame, "dbDetailMagnetItem"))
    rows = page.findChildren(QFrame, "dbDetailMagnetItem")
    assert rows[0].findChild(QLabel, "dbDetailChipSub") is not None
    assert rows[0].findChild(QLabel, "dbDetailChipHd") is not None
    assert rows[1].findChild(QLabel, "dbDetailChipSub") is None
    assert rows[1].findChild(QLabel, "dbDetailChipHd") is None
    assert rows[0].findChild(QLabel, "dbDetailChipSub").text() == "中字"
    assert rows[0].findChild(QLabel, "dbDetailChipHd").text() == "高清"


def test_magnet_copy_to_clipboard(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), magnets=[Magnet()]))
    cb = QApplication.clipboard()
    cb.setText("")
    assert pump(qapp, lambda: page.findChild(QPushButton, "dbDetailCopyBtn") is not None)
    qapp.processEvents()
    btn = page.findChild(QPushButton, "dbDetailCopyBtn")
    QTest.mouseClick(btn, Qt.LeftButton)
    assert cb.text() == "magnet:?xt=urn:btih:ABC123&dn=test"
    assert btn.text() == "已复制 ✓"


def test_magnet_pikpak_chip(qapp, page_factory):
    magnets = [Magnet(pikpak_url="https://www.pikpak.com/s/xyz"), Magnet()]
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), magnets=magnets))
    assert pump(qapp, lambda: page.findChildren(QFrame, "dbDetailMagnetItem"))
    rows = page.findChildren(QFrame, "dbDetailMagnetItem")
    chip = rows[0].findChild(QLabel, "dbDetailChipPikpak")
    assert chip is not None and chip.text() == "PikPak"
    assert rows[1].findChild(QLabel, "dbDetailChipPikpak") is None


def test_magnets_empty_state(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), magnets=[]))
    assert pump(qapp, lambda: page.findChild(QLabel, "dbDetailMagnetsMsg").text() == "暂无磁力链接")
    assert page.findChild(QLabel, "dbDetailMagnetsMsg").isVisible()


# ── ⑧⑨⑩ related zones ─────────────────────────────────────────────────────
def test_related_strip(qapp, page_factory, png_urls):
    related = [RMovie(id=1, number="FANZA-302", title="相关作品甲", thumb_url=png_urls[0]),
               RMovie(id=2, number="FANZA-303", title="相关作品乙", thumb_url=png_urls[1])]
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(related=related)))
    cards = page.findChildren(QFrame, "dbDetailRelatedCard")
    assert len(cards) == 2
    nums = sorted(c.findChild(QLabel, "dbDetailCardNumber").text() for c in cards)
    assert nums == ["FANZA-302", "FANZA-303"]
    titles = {c.findChild(QLabel, "dbDetailCardTitle").text() for c in cards}
    assert titles == {"相关作品甲", "相关作品乙"}


def test_actor_movies_strip(qapp, page_factory, png_urls):
    actor_movies = [RMovie(id=3, number="FANZA-309", title="TA的作品", thumb_url=png_urls[2])]
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(actor_movies=actor_movies)))
    cards = page.findChildren(QFrame, "dbDetailActorCard")
    assert len(cards) == 1
    assert cards[0].findChild(QLabel, "dbDetailCardTitle").text() == "TA的作品"


def test_related_lists_cards(qapp, page_factory):
    lists = [RelatedList(id=1, name="清单一", movies_count=24, views_count=1024),
             RelatedList(id=2, name="清单二", movies_count=8, views_count=99)]
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), lists=lists))
    assert pump(qapp, lambda: page.findChildren(QFrame, "dbDetailListCard"))
    cards = page.findChildren(QFrame, "dbDetailListCard")
    assert len(cards) == 2
    names = {c.findChild(QLabel, "dbDetailListName").text() for c in cards}
    assert names == {"清单一", "清单二"}
    metas = {c.findChild(QLabel, "dbDetailListMeta").text() for c in cards}
    assert "24 部影片 · 1024 次浏览" in metas
    assert "8 部影片 · 99 次浏览" in metas


def test_related_sections_hidden_when_empty(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), lists=[]))
    assert not page.findChild(QWidget, "dbDetailRelated").isVisible()
    assert not page.findChild(QWidget, "dbDetailActorMovies").isVisible()
    assert pump(qapp, lambda: not page._workers)
    assert page.findChild(QLabel, "dbDetailListsMsg").isVisible()
    assert page.findChild(QLabel, "dbDetailListsMsg").text() == "暂无相关片单"


# ── loading / error / empty states ─────────────────────────────────────────
def test_error_unauthenticated(qapp, page_factory):
    client = StubClient(detail=make_detail(), detail_error=UnauthError("JWTVerificationError"))
    page = page_factory(client)
    assert pump(qapp, lambda: page.state == "error")
    assert page.error_kind == "unauth"
    assert "登录" in page.findChild(QLabel, "dbDetailErrorText").text()
    assert page.findChild(QPushButton, "dbDetailRetryBtn") is not None
    assert page._stack.currentIndex() == 1


def test_error_generic_message(qapp, page_factory):
    client = StubClient(detail=make_detail(), detail_error=RuntimeError("network down"))
    page = page_factory(client)
    assert pump(qapp, lambda: page.state == "error")
    assert page.error_kind == "error"
    txt = page.findChild(QLabel, "dbDetailErrorText").text()
    assert "详情加载失败" in txt and "network down" in txt


def test_empty_detail_state(qapp, page_factory):
    page = page_factory(StubClient(detail=None))
    assert pump(qapp, lambda: page.state == "error")
    assert page.error_kind == "empty"
    assert "未找到影片" in page.findChild(QLabel, "dbDetailErrorText").text()


def test_retry_after_error(qapp, page_factory):
    client = StubClient(detail=make_detail(), detail_error=RuntimeError("boom"))
    page = page_factory(client)
    assert pump(qapp, lambda: page.state == "error")
    client.detail_error = None
    QTest.mouseClick(page.findChild(QPushButton, "dbDetailRetryBtn"), Qt.LeftButton)
    assert pump(qapp, lambda: page.state == "content")
    assert page.findChild(QLabel, "dbDetailRelease").text() == "2023-06-14"


def test_lazy_load_order_and_counts(qapp, page_factory):
    """v0.90 replaces the four parallel requests: detail, then only what is unfolded, once each."""
    client = StubClient(detail=make_detail(), reviews=_reviews(3), magnets=[Magnet()],
                        lists=[RelatedList()], detail_delay=0.2)
    page = load_content(qapp, page_factory, client, unfold=())
    assert pump(qapp, lambda: not page._workers)
    assert [c[0] for c in client.calls] == ["detail", "magnets"]
    detail_end = client.calls[0][2]
    assert client.calls[1][1] >= detail_end
    for key, name in (("reviews", "reviews"), ("lists", "lists")):
        for on in (True, False, True):
            page.set_section_expanded(key, on, animate=False)
        assert pump(qapp, lambda: not page._workers)
        assert [c[0] for c in client.calls].count(name) == 1
    assert [c[0] for c in client.calls].count("detail") == 1
    page.reload()
    assert pump(qapp, lambda: page.state == "content" and not page._workers)
    assert [c[0] for c in client.calls].count("reviews") == 2   # still unfolded: part of the reload


# ── v0.89.1: what the user really sees (geometry, not only object existence) ─
def _inside(page, w) -> bool:
    from PySide6.QtCore import QPoint, QRect

    r = QRect(w.mapTo(page, QPoint(0, 0)), w.size())
    return w.isVisible() and w.width() > 40 and w.height() > 8 and page.rect().contains(r)


def _real_payload(png_urls, **over) -> dict:
    """The official v4 shape: everything nested below ``movie``."""
    movie = {
        "id": "4DvMXR", "number": "MIDA-912", "number_letter": "MIDA", "title": "标题",
        "origin_title": "原题", "cover_url": png_urls[0], "thumb_url": png_urls[0],
        "release_date": "2026-12-01", "duration": 160, "score": "4.3", "summary": "简介",
        "maker_name": "片商", "publisher_name": "发行商", "director_name": "导演",
        "series_name": "系列", "can_play": True,
        "tags": [{"id": i, "name": f"很长的标签名称{i}"} for i in range(40)],
        "actors": [{"id": "a", "name": "演员"}],
        "preview_video_url": "https://v.example/p.mp4",
        "preview_images": [{"large_url": png_urls[1], "thumb_url": png_urls[2]}],
        "relative_movies": [{"id": "r1", "number": "R-1", "title": "R", "thumb_url": png_urls[0]}],
        "actor_movies": [{"id": "a1", "number": "A-1", "title": "A", "cover_url": png_urls[1]}],
    }
    movie.update(over)
    return {"share_info": {}, "show_vip_banner": False, "movie": movie}


def test_real_nested_payload_renders_seven_elements(qapp, page_factory, png_urls):
    client = StubClient(detail=_real_payload(png_urls), reviews=_reviews(2), magnets=[Magnet()],
                        lists=[RelatedList()])
    page = load_content(qapp, page_factory, client)
    assert pump(qapp, lambda: not page._workers)
    qapp.processEvents()
    assert page.findChild(QLabel, "dbDetailNumber").text() == "MIDA-912"
    assert page.findChild(QLabel, "dbDetailRelease").text() == "2026-12-01"
    assert page.findChild(QLabel, "dbDetailPublisher").text() == "发行商"
    assert len(page.findChildren(QLabel, "dbDetailTag")) == 40
    for name in DbDetailPage._SECTION_ORDER:
        assert page.findChild(QWidget, name).isVisible(), name
    for name in ("dbDetailThumb", "dbDetailRelatedCard", "dbDetailActorCard"):
        w = page.findChild(QWidget, name)
        assert w.width() > 100 and w.height() > 80 and w.parentWidget().width() > 100
        assert w.parentWidget().height() >= w.height()
    assert page._scroll.widget().width() <= page._scroll.viewport().width()
    page.resize(700, 600)
    qapp.processEvents()
    assert page._scroll.widget().width() <= page._scroll.viewport().width()


@pytest.mark.parametrize("theme", ["obsidian", "alabaster"])
def test_error_is_visible_and_contrasting(qapp, page_factory, theme):
    old = studio_theme.name
    studio_theme._resolved = theme
    studio_theme.theme_changed.emit(theme)
    try:
        page = page_factory(StubClient(detail_error=UnauthError("JavdbApiError: 请登录帐号")))
        assert pump(qapp, lambda: page.state == "error")
        page.resize(900, 420)
        qapp.processEvents()
        lbl = page.findChild(QLabel, "dbDetailErrorText")
        assert _inside(page, lbl) and "登录" in lbl.text()
        assert _inside(page, page._login_btn) and _inside(page, page._retry_btn)
        fg, bg = QColor(studio_theme.token("text")), QColor(studio_theme.token("bg"))
        assert abs(fg.lightness() - bg.lightness()) > 100
        assert page.grab().toImage().pixelColor(5, 5).lightness() == pytest.approx(bg.lightness(), abs=8)
    finally:
        studio_theme._resolved = old
        studio_theme.theme_changed.emit(old)


def test_loading_is_visible(qapp, page_factory):
    page = page_factory(StubClient(detail=make_detail(), detail_delay=0.5))
    assert page.state == "loading"
    assert _inside(page, page.findChild(QLabel, "dbDetailSkeletonText"))
    assert pump(qapp, lambda: page.state == "content")


def test_error_prefix_is_stripped(qapp, page_factory):
    page = page_factory(StubClient(detail_error=RuntimeError("JavdbApiError: 网络错误")))
    assert pump(qapp, lambda: page.state == "error")
    assert page._error_text.text() == "详情加载失败：网络错误"
    assert not page._login_btn.isVisible()


def test_empty_payload_is_a_visible_error(qapp, page_factory):
    page = page_factory(StubClient(detail={}))
    assert pump(qapp, lambda: page.state == "error") and page.error_kind == "empty"
    assert _inside(page, page._error_text)


def test_render_failure_becomes_visible_error(qapp, page_factory, monkeypatch):
    def boom(self):
        raise ValueError("坏数据")

    monkeypatch.setattr(DbDetailPage, "_render_detail", boom)
    page = page_factory(StubClient(detail=make_detail()))
    assert pump(qapp, lambda: page.state == "error")
    assert "坏数据" in page._error_text.text()


def test_login_and_movie_signals(qapp, page_factory, png_urls):
    page = page_factory(StubClient(detail_error=UnauthError("x")))
    assert pump(qapp, lambda: page.state == "error")
    logins: list = []
    page.request_login.connect(lambda: logins.append(1))
    QTest.mouseClick(page._login_btn, Qt.LeftButton)
    assert logins == [1]
    page = load_content(qapp, page_factory, StubClient(detail=_real_payload(png_urls)))
    qapp.processEvents()
    got: list = []
    page.request_movie.connect(got.append)
    card = page.findChild(QFrame, "dbDetailRelatedCard")
    QTest.mouseClick(card.findChild(QLabel, "dbDetailCardTitle"), Qt.LeftButton)
    QTest.mouseClick(page.findChild(QFrame, "dbDetailActorCard"), Qt.LeftButton)
    assert got == ["r1", "a1"]


def test_magnet_section_folds_and_esc_closes_the_gallery_first(qapp, page_factory, png_urls):
    """The bottom drawer became a fold section; Esc now belongs to the big-image gallery."""
    page = load_content(qapp, page_factory, StubClient(
        detail=make_detail(preview_images=png_urls), magnets=[Magnet()]))
    assert pump(
        qapp,
        lambda: (btn := page.findChild(QPushButton, "dbDetailCopyBtn")) is not None
        and btn.isVisible() and btn.width() > 30,
    )
    copy = page.findChild(QPushButton, "dbDetailCopyBtn")
    assert copy.isVisible() and copy.width() > 30
    page.set_section_expanded("magnets", False, animate=False)
    assert not copy.isVisible()
    assert page.consume_escape() is False
    page._open_gallery(0)
    assert pump(qapp, page._gallery_open)
    assert page.consume_escape() is True
    assert pump(qapp, lambda: not page._gallery_open())
    assert page.consume_escape() is False and page.state == "content"


def test_show_notice_and_play_busy(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    page.show_notice("此内容需要 VIP 权限", "warn")
    qapp.processEvents()
    assert _inside(page, page._notice) and page._notice.property("level") == "warn"
    page.show_notice("")
    assert not page._notice.isVisible()
    page.set_play_busy(True)
    assert not page._play_btn.isEnabled()
    page.set_play_busy(False)
    assert page._play_btn.isEnabled() and page._play_btn.text() == "在线播放"


def test_cannot_play_is_explained(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(can_play=False)))
    qapp.processEvents()
    assert page._play_hint.isVisible() and "暂不支持" in page._play_hint.text()
    assert page._play_hint.width() > 40 and page._play_hint.height() > 8
    page.set_play_busy(True)
    page.set_play_busy(False)
    assert not page._play_btn.isEnabled()


def test_images_come_from_the_injected_fetcher(qapp, tmp_path, png_urls):
    raw = (tmp_path / "img0.png").read_bytes()
    base = f"https://x.example/{time.time_ns()}"
    good, bad = base + "-l.jpg", base + "-bad.jpg"
    seen: list = []
    d = make_detail(preview_images=[{"thumb_url": base + "-s1.jpg", "large_url": good},
                                    {"thumb_url": base + "-s2.jpg", "large_url": bad}])

    def fetch(url):
        seen.append(url)
        if url == bad:
            raise RuntimeError("HTTP 404")
        return raw

    page = DbDetailPage(StubClient(detail=d), "m", image_fetcher=fetch)
    try:
        page.show()
        assert pump(qapp, lambda: page.state == "content")
        page._open_gallery(1)
        assert pump(qapp, lambda: "大图加载失败" in page._notice.text())
        assert not page._gallery_open()
        page._open_gallery(0)
        assert pump(qapp, page._gallery_open)      # opens although image 2 failed
        assert page._gallery.current_url == good
        assert good in seen and base + "-s1.jpg" in seen
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()


def test_cover_click_previews(qapp, page_factory, png_urls):
    page = load_content(qapp, page_factory, StubClient(detail=_real_payload(png_urls)))
    got: list = []
    page.request_preview.connect(got.append)
    QTest.mouseClick(page._cover_label, Qt.LeftButton)
    assert got == ["https://v.example/p.mp4"]


# ── v0.90: the side panel ──────────────────────────────────────────────────
def _rich(png_urls):
    return StubClient(
        detail=_real_payload(png_urls, title="很长的标题" * 30, maker_name="没有空格的片商名" * 12,
                             magnets_count=6, reviews_count=128),
        reviews=[Review(username="x" * 120, content="无空格" * 200)],
        magnets=[Magnet(name="N" * 300, size=2000.0), Magnet(name="b", size=5000.0, cnsub=False),
                 Magnet(name="c", size=900.0, hd=False)],
        lists=[RelatedList(name="片单" * 60)])


def test_folded_headers_are_low_and_summarised(qapp, page_factory, png_urls):
    page = load_content(qapp, page_factory, _rich(png_urls), unfold=())
    assert pump(qapp, lambda: not page._workers)
    assert {k for k, sec in page._folds.items() if sec.expanded} == {"magnets"}
    page.set_section_expanded("magnets", False, animate=False)
    assert pump(qapp, lambda: all(sec.height() <= 48 for sec in page._folds.values()))
    texts = {k: sec.summary_label.text() for k, sec in page._folds.items()}
    assert texts["magnets"] == "3 条 · 中字 2 · 高清 2 · 最大 4.88 GB"
    assert texts["reviews"] == "128 条" and texts["lists"] == "展开查看"
    assert "导演" in texts["meta"] and texts["related"].startswith("1 部")
    for sec in page._folds.values():
        assert sec.summary_label.isVisible() and sec.header.height() <= 48
    page.set_section_expanded("reviews", True)
    sec = page.section("reviews")
    assert pump(qapp, lambda: not page._workers and sec.height() > 150)     # grew with its content
    assert pump(qapp, lambda: sec.body.height() >= sec.body.heightForWidth(sec.body.width()) - 2)


def test_fold_state_lives_in_the_process_only(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()), unfold=("meta",))
    page.set_section_expanded("magnets", False, animate=False)
    again = load_content(qapp, page_factory, StubClient(detail=make_detail()), unfold=())
    assert again.section("meta").expanded and not again.section("magnets").expanded


def test_header_is_operated_by_mouse_and_keyboard(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()), unfold=())
    sec = page.section("meta")
    assert sec.header.focusPolicy() & Qt.TabFocus
    QTest.keyClick(sec.header, Qt.Key_Space)
    assert sec.expanded
    QTest.keyClick(sec.header, Qt.Key_Return)
    assert not sec.expanded
    QTest.mouseClick(sec.header, Qt.LeftButton)
    assert sec.expanded
    assert pump(qapp, lambda: page.findChild(QLabel, "dbDetailRelease").isVisible())


@pytest.mark.parametrize("width", [420, 540, 1400])
@pytest.mark.parametrize("full", [False, True])
def test_no_horizontal_overflow(qapp, page_factory, png_urls, width, full):
    page = load_content(qapp, page_factory, _rich(png_urls))
    page.set_expanded_mode(full)
    page.resize(width, 800)
    assert pump(qapp, lambda: not page._workers)
    QTest.qWait(50)
    assert page.width() == width
    vw = page._scroll.viewport().width()
    assert page._scroll.widget().width() <= vw
    for w in page._content.findChildren(QWidget):
        if w.isVisible() and not any(p.objectName() == "dbDetailStripInner" for p in _parents(w)):
            right = w.mapTo(page._scroll.widget(), w.rect().topRight()).x()
            assert right <= vw, (w.objectName(), right, vw)
    for b in page._actions.findChildren(QPushButton):
        if b.isVisible():
            assert _inside(page, b), b.text()
    for b in (page._prev_btn, page._next_btn, page._expand_btn, page._close_btn):
        assert page.rect().contains(b.mapTo(page, b.rect().bottomRight()))


def _parents(w):
    out = [w]
    while w.parentWidget() is not None:
        w = w.parentWidget()
        out.append(w)
    return out


def test_bottom_bar_stays_while_scrolling_and_hides_without_content(qapp, page_factory, png_urls):
    page = load_content(qapp, page_factory, _rich(png_urls))
    page.resize(540, 700)
    assert pump(qapp, lambda: not page._workers)
    y = page._actions.y()
    page._scroll.verticalScrollBar().setValue(400)
    qapp.processEvents()
    assert page._scroll.verticalScrollBar().value() > 0 and page._actions.y() == y
    assert _inside(page, page._play_btn)
    page = page_factory(StubClient(detail_error=UnauthError("x")))
    assert pump(qapp, lambda: page.state == "error")
    assert not page._actions.isVisible()


def test_topbar_signals_and_modes(qapp, page_factory):
    page = load_content(qapp, page_factory, StubClient(detail=make_detail()))
    got: list = []
    page.request_prev.connect(lambda: got.append("prev"))
    page.request_next.connect(lambda: got.append("next"))
    page.request_expand.connect(got.append)
    page.request_close.connect(lambda: got.append("close"))
    page.request_enqueue.connect(got.append)
    QTest.mouseClick(page._prev_btn, Qt.LeftButton)          # disabled until the host says so
    page.set_nav_enabled(True, True)
    for b in (page._prev_btn, page._next_btn, page._expand_btn):
        QTest.mouseClick(b, Qt.LeftButton)
    page.set_expanded_mode(True)
    assert page.expanded_mode and "还原" in page._expand_btn.toolTip()
    QTest.mouseClick(page._expand_btn, Qt.LeftButton)
    QTest.mouseClick(page._close_btn, Qt.LeftButton)
    QTest.mouseClick(page._queue_btn, Qt.LeftButton)
    assert got == ["prev", "next", True, False, "close", "m-001"]
    page.set_play_busy(True)
    assert not page._queue_btn.isEnabled()


def test_magnet_filter_sort_and_send(qapp, page_factory):
    rows = [Magnet(name="mid", size=2000.0, hd=False), Magnet(name="big", size=5000.0, cnsub=False),
            Magnet(name="small", size=900.0, magnet_uri="")]
    page = load_content(qapp, page_factory, StubClient(detail=make_detail(), magnets=rows))
    assert pump(qapp, lambda: len(page.findChildren(QFrame, "dbDetailMagnetItem")) == 3)

    def shown():
        return [page._magnets_v.itemAt(i).widget().findChild(QLabel, "dbDetailMagnetName").text()
                for i in range(page._magnets_v.count())]

    assert shown() == ["mid", "big", "small"]
    assert page._magnet_filter._buttons["cnsub"].text() == "中字 2"
    QTest.mouseClick(page._magnet_sort_btn, Qt.LeftButton)
    assert shown() == ["big", "mid", "small"]
    QTest.mouseClick(page._magnet_sort_btn, Qt.LeftButton)
    assert shown() == ["small", "mid", "big"]
    QTest.mouseClick(page._magnet_filter._buttons["cnsub"], Qt.LeftButton)
    assert shown() == ["small", "mid"]
    QTest.mouseClick(page._magnet_filter._buttons["hd"], Qt.LeftButton)
    assert shown() == ["small", "big"]
    sent: list = []
    page.request_send_magnet.connect(sent.append)
    for i in range(page._magnets_v.count()):
        page._magnets_v.itemAt(i).widget().findChild(QPushButton, "dbDetailSendBtn").click()
    assert sent == ["magnet:?xt=urn:btih:ABC123&dn=test"]       # no uri: the button is disabled


def test_unauth_section_offers_login(qapp, page_factory):
    page = load_content(qapp, page_factory,
                        StubClient(detail=make_detail(), magnets_error=UnauthError("请登录帐号")), unfold=())
    assert pump(qapp, lambda: page._magnets_retry.isVisible())
    assert "登录" in page._magnets_msg.text()
    got: list = []
    page.request_login.connect(lambda: got.append(1))
    QTest.mouseClick(page._magnets_retry, Qt.LeftButton)
    assert got == [1]


def test_context_snapshot_and_signal(qapp, page_factory, png_urls):
    client = _rich(png_urls)
    ready = threading.Event()
    orig_detail = client.movie_detail

    def gated_detail(movie_id):
        ready.wait(timeout=5.0)
        return orig_detail(movie_id)

    client.movie_detail = gated_detail
    hits: list = []
    try:
        page = page_factory(client)
        page.context_changed.connect(lambda: hits.append(1))
    finally:
        ready.set()
    assert pump(qapp, lambda: page.state == "content" and not page._workers)
    page.set_section_expanded("reviews", True, animate=False)
    assert pump(qapp, lambda: not page._workers)
    snap = page.context_snapshot()
    assert len(snap["magnets"]) == 3 and len(snap["reviews"]) == 1
    assert snap["preview_urls"] == (png_urls[2],) and len(hits) == 3
    assert pump(qapp, lambda: snap["pixmap_for"](png_urls[2]) is not None)
    assert snap["pixmap_for"]("https://x.example/none.jpg") is None


def test_nothing_is_written_to_disk(qapp, page_factory, png_urls, tmp_path, monkeypatch):
    import os

    root = tmp_path / "profile"
    root.mkdir()
    for var in ("APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(var, str(root))
    page = load_content(qapp, page_factory, _rich(png_urls))
    assert pump(qapp, lambda: not page._workers and not page._images._active)
    page._open_gallery(0)
    assert pump(qapp, page._gallery_open)
    assert [f for _d, _s, fs in os.walk(root) for f in fs] == []


def test_injected_fetcher_never_reads_local_files(qapp, png_urls):
    seen: list = []
    page = DbDetailPage(StubClient(detail=make_detail(cover_url=png_urls[0])), "m",
                        image_fetcher=lambda u: seen.append(u) or b"x")
    try:
        page.show()
        assert pump(qapp, lambda: page.state == "content" and not page._images._active)
        assert seen == []
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()


def test_image_memory_is_bounded(qapp, png_urls, monkeypatch):
    monkeypatch.setattr(parts, "MAX_FULL", 2)
    images = parts.MemImages()
    try:
        for u in png_urls:
            images.request(u)
        assert pump(qapp, lambda: not images._active and not images._queue)
        assert len(images._full) == 2
        assert images._full_bytes == sum(i.sizeInBytes() for i in images._full.values())
        missing = png_urls[0] + ".missing"
        failed: list = []
        images.failed.connect(failed.append)
        images.request(missing)
        assert pump(qapp, lambda: failed == [missing])
        images.request(missing)
        assert not images._active                 # a failure is remembered ...
        images.retry(missing)
        assert pump(qapp, lambda: failed == [missing, missing])   # ... unless the user asks again
    finally:
        images.shutdown()


def test_panel_copy_discloses_nothing(qapp, page_factory, png_urls):
    from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

    page = load_content(qapp, page_factory, _rich(png_urls))
    assert pump(qapp, lambda: not page._workers)
    for w in page.findChildren(QLabel) + page.findChildren(QPushButton):
        for text in (w.text(), w.toolTip(), w.accessibleName()):
            assert not FORBIDDEN_DISCLOSURE_RE.search(text or ""), text

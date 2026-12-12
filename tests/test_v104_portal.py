"""v1.0.4 portal regressions: B17 (Comic resume/chapter-ID anchor), B18 (VHub interrupted load), B19 (VHub strict source/query binding)."""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from cozone.core import vhub_registry
from cozone.core.comic_models import Chapter, ChapterPage, ComicDetail, ComicError, ComicItem, PageRef
from cozone.core.comic_store import ComicStore
from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubCategory,
    VhubStreamResult,
    VhubVideoItem,
)
from cozone.core.vhub_registry import VhubSourceEntry
from cozone.gui.studio import db_portal as db_portal_mod
from cozone.gui.studio import vhub_browser as vb_mod
from cozone.gui.studio import vhub_section as vs_mod
from cozone.gui.studio.comic_section import _DATA as _COMIC_DATA, ComicSection
from cozone.gui.studio.db_portal import DbPortalOverlay, close_portal
from cozone.gui.studio.db_section import (
    DbSectionPage,
    DbSectionProvider,
    register_db_section,
    reset_db_sections,
)
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.vhub_section import VhubSection
from tests.qt_helpers import qapp as _shared_qapp


# --------------------------------------------------------------------------- helpers & offline fixtures


@pytest.fixture
def app(request) -> QApplication:
    inst = _shared_qapp(request)
    studio_theme.apply("obsidian", app=inst)
    return inst


def _flush_qt(app: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


def _save_shot(widget: QWidget, name: str, app: QApplication) -> None:
    root = os.environ.get("V104_SHOTS")
    if not root:
        return
    out = Path(root)
    out.mkdir(parents=True, exist_ok=True)
    app.processEvents()
    pix = widget.grab()
    assert not pix.isNull() and pix.width() > 0 and pix.height() > 0
    assert pix.save(str(out / name))


def _make_comic_png(label: str) -> bytes:
    img = QImage(420, 580, QImage.Format_ARGB32)
    img.fill(QColor("#141720"))
    painter = QPainter(img)
    painter.setPen(QColor("#38bdf8"))
    painter.drawRect(12, 12, 396, 556)
    font = QFont()
    font.setPointSize(18)
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor("#f4f4f5"))
    painter.drawText(img.rect(), Qt.AlignCenter, label)
    painter.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


class _OfflineComicSource:
    """Offline controllable 200-chapter comic source supporting pagination, reorder, and invalidation."""

    title = "OfflineWebtoon"
    category = ""
    reading = "single"
    right_to_left = False

    def __init__(self, item: ComicItem, *, total: int = 200, page_size: int = 100) -> None:
        self.book = item
        self.total = total
        self.page_size = page_size
        self.descending = False
        self.removed_ids: set[str] = set()
        self.broken_page_ids: set[str] = set()
        self._png_cache: dict[str, bytes] = {}

    def _all_chapters(self) -> list[Chapter]:
        nums = list(range(self.total, 0, -1)) if self.descending else list(range(1, self.total + 1))
        return [
            Chapter(str(n), f"第 {n} 话", str(n), pages=6)
            for n in nums
            if str(n) not in self.removed_ids
        ]

    def detail(self, _book_id: str, _stop=None) -> ComicDetail:
        return ComicDetail(
            self.book,
            authors=("离线作者",),
            tags=("奇幻", "冒险"),
            description="用于 B17 目录分页与阅读锚点分离验证的离线可控作品。",
        )

    def chapters(self, _book_id: str, page: int, _stop=None) -> ChapterPage:
        all_ch = self._all_chapters()
        p = max(1, int(page or 1))
        start = (p - 1) * self.page_size
        end = start + self.page_size
        slice_ch = all_ch[start:end]
        return ChapterPage(slice_ch, p, end < len(all_ch), len(all_ch))

    def pages(self, chapter_id: str, _stop=None) -> list[PageRef]:
        cid = str(chapter_id)
        if cid in self.removed_ids or cid in self.broken_page_ids:
            raise ComicError("该章节已下架或不存在", "missing")
        return [PageRef(cid, i, f"{cid}:{i + 1}") for i in range(6)]

    def read(self, ref, _stop=None) -> bytes:
        key = getattr(ref, "url", str(ref))
        cached = self._png_cache.get(key)
        if cached is None:
            cached = _make_comic_png(f"Chapter/Page {key}")
            self._png_cache[key] = cached
        return cached

    def page_url(self, book_id: str) -> str:
        return f"https://offline.example.invalid/book/{book_id}"


def _wait_comic_idle(sec: ComicSection, app: QApplication, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if sec._worker is None:
            app.processEvents()
            return
        time.sleep(0.005)
    raise TimeoutError("ComicSection foreground worker did not settle in time")


class _FakeVhubAdapter:
    requires_webengine_catalog = False
    requires_webengine_stream = False
    lite_compatible = True

    def __init__(self, key: str, title: str, categories: tuple[VhubCategory, ...] = ()) -> None:
        self.key = key
        self.title = title
        self.active_base = f"https://{key}.example.invalid"
        self.mirrors = (self.active_base,)
        self._cats = categories or (
            VhubCategory("latest", "最新"),
            VhubCategory("hot", "热门"),
        )

    def categories(self) -> tuple[VhubCategory, ...]:
        return self._cats

    def build_list_url(self, category: str = "", page: int = 1) -> str:
        return f"{self.active_base}/list?cat={category}&pg={page}"

    def build_search_url(self, query: str, page: int = 1) -> str:
        return f"{self.active_base}/search?q={query}&pg={page}"


class _ControllableCatalogLoader(QObject):
    loaded = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self._seq = 0
        self.calls: list[dict[str, Any]] = []
        self.canceled: list[str] = []

    def load_async(self, adapter, *, category: str = "", page: int = 1, query: str = "", profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"req-{self._seq}"
        self.calls.append(
            {
                "req_id": req_id,
                "site_key": adapter.key,
                "category": str(category or ""),
                "page": int(page),
                "query": str(query or ""),
            }
        )
        return req_id

    def cancel(self, req_id: str = "") -> None:
        self.canceled.append(str(req_id))

    def shutdown(self) -> None:
        pass


class _ControllableStreamResolver(QObject):
    resolved = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self._seq = 0
        self.calls: list[dict[str, Any]] = []
        self.canceled: list[str] = []

    def resolve_async(self, item: VhubVideoItem, *, adapter=None, profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"sreq-{self._seq}"
        self.calls.append(
            {
                "req_id": req_id,
                "item_site": str(getattr(item, "site_key", "") or ""),
                "adapter_key": str(getattr(adapter, "key", "") or ""),
                "video_id": str(getattr(item, "video_id", "") or ""),
            }
        )
        return req_id

    def cancel(self, req_id: str = "") -> None:
        self.canceled.append(str(req_id))

    def shutdown(self) -> None:
        pass


class _StubPlayerBridge(QObject):
    resolve_item_requested = Signal(object)
    player_closed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.played: list[tuple[VhubVideoItem, Any]] = []

    def play_stream(self, item: VhubVideoItem, stream: Any, queue=()) -> bool:
        self.played.append((item, stream))
        return True

    def stop_and_close(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


class _StubPortalSection(DbSectionPage):
    def __init__(self, key: str, object_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.section_key = key
        self.setObjectName(object_name)


def _install_offline_vhub_sources(monkeypatch: pytest.MonkeyPatch) -> dict[str, _FakeVhubAdapter]:
    monkeypatch.setattr(vs_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vs_mod, "make_vhub_profile", lambda parent=None: None)

    adapters = {
        "site_alpha": _FakeVhubAdapter(
            "site_alpha",
            "甲站直连",
            (VhubCategory("cat_new", "最新"), VhubCategory("cat_doc", "纪录")),
        ),
        "site_beta": _FakeVhubAdapter(
            "site_beta",
            "乙站直连",
            (VhubCategory("cat_b1", "推荐"), VhubCategory("cat_b2", "精选")),
        ),
    }
    entries = [
        VhubSourceEntry(
            key="site_alpha",
            title="甲站直连",
            kind="builtin_maccms",
            enabled=True,
            entry_url=adapters["site_alpha"].active_base,
            requires_webengine=False,
        ),
        VhubSourceEntry(
            key="site_beta",
            title="乙站直连",
            kind="builtin_maccms",
            enabled=True,
            entry_url=adapters["site_beta"].active_base,
            requires_webengine=False,
        ),
    ]
    monkeypatch.setattr(vhub_registry, "active_sources", lambda lite_mode=False: list(entries))
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda key: adapters.get(str(key)))
    return adapters


def _make_vhub_items(site_key: str, prefix: str, count: int = 3) -> tuple[VhubVideoItem, ...]:
    return tuple(
        VhubVideoItem(
            site_key=site_key,
            video_id=f"{prefix}-{i}",
            title=f"{prefix} 示例视频 {i}",
            url=f"https://{site_key}.example.invalid/v/{prefix}-{i}",
            cover_url="",
            duration="12:34",
        )
        for i in range(1, count + 1)
    )


# --------------------------------------------------------------------------- B17: Comic directory page vs reading anchor


def test_b17_resume_by_chapter_id_separates_browse_page_and_steps_12_to_11_and_13(
    app: QApplication, tmp_path: Path
) -> None:
    book = ComicItem("webtoon", "book-200", "双百话离线漫画")
    source = _OfflineComicSource(book, total=200, page_size=100)
    sec = ComicSection(store=ComicStore(tmp_path / "comic_db"), webtoon=source)
    try:
        sec.resize(1200, 760)
        sec.show()
        sec._open_item(book)
        _wait_comic_idle(sec, app)
        assert sec.chapter_pager.page == 1
        assert sec.list.count() == 100

        # Read Chapter 12 and advance to page index 2 (page 3/6) so exact page offset is also preserved.
        sec.list.itemActivated.emit(sec.list.item(11))
        _wait_comic_idle(sec, app)
        assert sec._chapter is not None and sec._chapter.id == "12"
        sec.reader.canvas.goto(2)
        sec.reader.flush()

        # Return to directory and browse Page 2 (chapters 101..200).
        sec._close_reader()
        _wait_comic_idle(sec, app)
        sec.chapter_pager.changed.emit(2)
        _wait_comic_idle(sec, app)
        assert sec.chapter_pager.page == 2
        assert sec.list.item(0).data(_COMIC_DATA).id == "101"

        # Click Continue: must restore Chapter 12 by ID at page index 2 with accurate prev(11) & next(13).
        sec.read_button.click()
        _wait_comic_idle(sec, app)
        assert sec.stack.currentWidget() is sec.reader
        assert sec._chapter is not None and sec._chapter.id == "12"
        assert sec.reader.canvas.current == 2
        assert sec.reader.prev_chapter.isEnabled() is True
        assert sec.reader.next_chapter.isEnabled() is True
        _save_shot(sec, "B17-comic-resume-ch12.png", app)

        # Verify 12 -> 11 -> 12 -> 13 stepping.
        sec.reader.prev_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "11"

        sec.reader.next_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "12"

        sec.reader.next_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "13"

        # Closing reader back to directory must keep the user's directory browse page on Page 2 (101..200).
        sec._close_reader()
        _wait_comic_idle(sec, app)
        assert sec.chapter_pager.page == 2
        assert sec.list.item(0).data(_COMIC_DATA).id == "101"
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(app)


def test_b17_cross_page_bidirectional_100_101_and_first_last_chapter_boundaries(
    app: QApplication, tmp_path: Path
) -> None:
    book = ComicItem("webtoon", "book-bounds", "边界与跨页漫画")
    source = _OfflineComicSource(book, total=200, page_size=100)
    sec = ComicSection(store=ComicStore(tmp_path / "comic_db2"), webtoon=source)
    try:
        sec.resize(1200, 760)
        sec.show()
        sec._open_item(book)
        _wait_comic_idle(sec, app)

        # 1) First chapter (Ch 1): read Ch 1, browse directory Page 2, click Continue.
        sec.list.itemActivated.emit(sec.list.item(0))
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "1"
        sec._close_reader()
        sec.chapter_pager.changed.emit(2)
        _wait_comic_idle(sec, app)
        assert sec.chapter_pager.page == 2

        sec.read_button.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "1"
        assert sec.reader.prev_chapter.isEnabled() is False
        assert sec.reader.next_chapter.isEnabled() is True
        sec.reader.next_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "2"

        # 2) Cross-page bidirectional 100 <-> 101 while directory browse page remains on Page 2.
        sec._close_reader()
        sec.chapter_pager.changed.emit(1)
        _wait_comic_idle(sec, app)
        sec.list.itemActivated.emit(sec.list.item(99))
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "100"
        assert sec.reader.prev_chapter.isEnabled() is True
        assert sec.reader.next_chapter.isEnabled() is True

        sec.reader.next_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "101"
        assert sec.reader.prev_chapter.isEnabled() is True
        assert sec.reader.next_chapter.isEnabled() is True
        _save_shot(sec, "B17-comic-cross-page-101.png", app)

        sec.reader.prev_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "100"
        assert sec.reader.prev_chapter.isEnabled() is True
        assert sec.reader.next_chapter.isEnabled() is True

        # 3) Last chapter (Ch 200): read Ch 200 on Page 2, flip directory back to Page 1, click Continue.
        sec._close_reader()
        sec.chapter_pager.changed.emit(2)
        _wait_comic_idle(sec, app)
        sec.list.itemActivated.emit(sec.list.item(99))
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "200"
        sec._close_reader()
        sec.chapter_pager.changed.emit(1)
        _wait_comic_idle(sec, app)
        assert sec.chapter_pager.page == 1

        sec.read_button.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "200"
        assert sec.reader.next_chapter.isEnabled() is False
        assert sec.reader.prev_chapter.isEnabled() is True
        sec.reader.prev_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "199"
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(app)


def test_b17_directory_reorder_and_invalid_chapter_explicit_notice(
    app: QApplication, tmp_path: Path
) -> None:
    book = ComicItem("webtoon", "book-reorder", "目录重排与失效提示")
    source = _OfflineComicSource(book, total=200, page_size=100)
    sec = ComicSection(store=ComicStore(tmp_path / "comic_db3"), webtoon=source)
    try:
        sec.resize(1200, 760)
        sec.show()
        sec._open_item(book)
        _wait_comic_idle(sec, app)

        # Read Ch 12 in ascending order (1..200, Page 1).
        sec.list.itemActivated.emit(sec.list.item(11))
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "12"
        sec._close_reader()
        _wait_comic_idle(sec, app)

        # Reorder catalog on source to descending (200..1), where Ch 12 moves to Page 2 between 13 and 11.
        source.descending = True
        sec.read_button.click()
        _wait_comic_idle(sec, app)
        assert sec.stack.currentWidget() is sec.reader
        assert sec._chapter.id == "12"
        assert sec.reader.prev_chapter.isEnabled() is True
        assert sec.reader.next_chapter.isEnabled() is True

        sec.reader.prev_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "13"

        sec.reader.next_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "12"

        sec.reader.next_chapter.click()
        _wait_comic_idle(sec, app)
        assert sec._chapter.id == "11"

        # Return to directory; invalidate saved chapter "11" by removing it from the catalog.
        sec._close_reader()
        _wait_comic_idle(sec, app)
        source.removed_ids.add("11")
        sec.read_button.click()
        _wait_comic_idle(sec, app)

        assert sec.stack.currentIndex() == 1
        assert sec.detail_state.isVisible() is True
        notice_txt = sec.detail_state.label.text()
        assert ("失效" in notice_txt) or ("不存在" in notice_txt) or ("下架" in notice_txt)
        _save_shot(sec, "B17-comic-invalid-chapter.png", app)
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(app)


# --------------------------------------------------------------------------- B18: VHub canceled query restart & timeout retry


def test_b18_portal_switch_during_first_load_search_and_paging_restarts_cleanly(
    app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_offline_vhub_sources(monkeypatch)
    loader = _ControllableCatalogLoader()
    resolver = _ControllableStreamResolver()
    bridge = _StubPlayerBridge()

    host = QWidget()
    host.resize(1240, 780)
    host.show()
    app.processEvents()

    reset_db_sections()
    try:
        register_db_section(
            DbSectionProvider(
                key="javdb",
                title="影视",
                icon="film",
                order=10,
                enabled=True,
                factory=lambda _p: _StubPortalSection("javdb", "dbJavdbSection"),
            )
        )
        register_db_section(
            DbSectionProvider(
                key="comic",
                title="漫画",
                icon="book",
                order=20,
                enabled=True,
                factory=lambda _p: _StubPortalSection("comic", "dbComicSection"),
            )
        )
        register_db_section(
            DbSectionProvider(
                key="vhub",
                title="聚合视频",
                icon="tv",
                order=30,
                enabled=True,
                factory=lambda p: VhubSection(
                    host=getattr(p, "_studio", None),
                    catalog_loader=loader,
                    stream_resolver=resolver,
                    player_bridge=bridge,
                ),
            )
        )

        portal = DbPortalOverlay(host)
        portal.resize(1240, 780)
        portal.show()

        # 1) First load interrupted by switching to comic and back.
        assert portal.switch_section("vhub", {}) is True
        app.processEvents()
        vhub: VhubSection = portal._sections["vhub"]
        assert len(loader.calls) == 1
        req_first = loader.calls[-1]["req_id"]
        assert vhub._catalog_req_id == req_first

        assert portal.switch_section("comic", {}) is True
        app.processEvents()
        assert req_first in loader.canceled
        assert vhub._catalog_req_id == ""
        labels_while_away = [lbl.text() for lbl in vhub.state.findChildren(QLabel) if not vhub.state.isHidden()]
        assert not any("正在" in t for t in labels_while_away)

        # Late callback for canceled req_first must be completely ignored.
        loader.loaded.emit(
            req_first,
            VhubCatalogPage(site_key="site_alpha", items=_make_vhub_items("site_alpha", "StaleFirst"), page=1),
        )
        app.processEvents()
        assert vhub.card_model.rowCount() == 0

        # Returning to vhub must restart the interrupted initial query (exactly 1 new request).
        assert portal.switch_section("vhub", {}) is True
        app.processEvents()
        assert len(loader.calls) == 2
        req_first_restarted = loader.calls[-1]["req_id"]
        assert vhub._catalog_req_id == req_first_restarted
        assert loader.calls[-1]["site_key"] == "site_alpha"
        assert loader.calls[-1]["page"] == 1
        assert loader.calls[-1]["query"] == ""

        loader.loaded.emit(
            req_first_restarted,
            VhubCatalogPage(
                site_key="site_alpha",
                items=_make_vhub_items("site_alpha", "AlphaP1"),
                page=1,
                has_next=True,
            ),
        )
        app.processEvents()
        assert vhub.card_model.rowCount() == 3
        assert vhub._catalog_req_id == ""

        # Leaving and returning AFTER load completed must NOT fire redundant requests.
        assert portal.switch_section("comic", {}) is True
        assert portal.switch_section("vhub", {}) is True
        app.processEvents()
        assert len(loader.calls) == 2

        # 2) Search interrupted by switching to comic and back.
        vhub.search_edit.setText("星际漫游")
        vhub._on_search()
        app.processEvents()
        assert len(loader.calls) == 3
        req_search_1 = loader.calls[-1]["req_id"]
        assert loader.calls[-1]["query"] == "星际漫游"

        assert portal.switch_section("comic", {}) is True
        app.processEvents()
        assert req_search_1 in loader.canceled
        assert vhub._catalog_req_id == ""

        # Late callback from canceled search must be ignored.
        loader.loaded.emit(
            req_search_1,
            VhubCatalogPage(site_key="site_alpha", items=_make_vhub_items("site_alpha", "CanceledSearch"), page=1),
        )
        app.processEvents()
        assert vhub.card_model.rowCount() == 0

        assert portal.switch_section("vhub", {}) is True
        app.processEvents()
        assert len(loader.calls) == 4
        req_search_2 = loader.calls[-1]["req_id"]
        assert vhub._catalog_req_id == req_search_2
        assert loader.calls[-1]["query"] == "星际漫游"
        assert loader.calls[-1]["page"] == 1

        loader.loaded.emit(
            req_search_2,
            VhubCatalogPage(
                site_key="site_alpha",
                items=_make_vhub_items("site_alpha", "SearchHit"),
                page=1,
                has_next=True,
            ),
        )
        app.processEvents()
        assert vhub.card_model.rowCount() == 3
        _save_shot(portal, "B18-vhub-restarted-search.png", app)

        # 3) Pagination interrupted by switching to comic and back.
        vhub._on_page(2)
        app.processEvents()
        assert len(loader.calls) == 5
        req_page2_1 = loader.calls[-1]["req_id"]
        assert loader.calls[-1]["page"] == 2

        assert portal.switch_section("comic", {}) is True
        app.processEvents()
        assert req_page2_1 in loader.canceled
        assert vhub._catalog_req_id == ""

        assert portal.switch_section("vhub", {}) is True
        app.processEvents()
        assert len(loader.calls) == 6
        req_page2_2 = loader.calls[-1]["req_id"]
        assert vhub._catalog_req_id == req_page2_2
        assert loader.calls[-1]["page"] == 2
        assert loader.calls[-1]["query"] == "星际漫游"

        loader.loaded.emit(
            req_page2_2,
            VhubCatalogPage(
                site_key="site_alpha",
                items=_make_vhub_items("site_alpha", "SearchP2"),
                page=2,
                has_next=False,
            ),
        )
        app.processEvents()
        assert vhub.card_model.rowCount() == 3
        assert vhub._page == 2
    finally:
        close_portal(host)
        host.close()
        host.deleteLater()
        reset_db_sections()
        db_portal_mod.register_default_db_sections()
        _flush_qt(app)


def test_b18_controllable_delay_timeout_has_retry_and_repeated_enter_no_callback_accumulation(
    app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_offline_vhub_sources(monkeypatch)
    loader = _ControllableCatalogLoader()
    resolver = _ControllableStreamResolver()
    bridge = _StubPlayerBridge()

    vhub = VhubSection(
        catalog_loader=loader,
        stream_resolver=resolver,
        player_bridge=bridge,
    )
    try:
        vhub.resize(1120, 700)
        vhub.show()
        # Configure a short controllable catalog timeout (70ms) so hung requests recover deterministically.
        vhub.set_catalog_timeout_ms(70)

        # Repeated enter/leave cycles (4x) + redundant on_enter while active must not accumulate callbacks.
        canceled_ids: list[str] = []
        for _ in range(4):
            vhub.on_enter()
            vhub.on_enter()  # redundant enter while request already active -> must NOT send duplicate request
            app.processEvents()
            assert vhub._catalog_req_id != ""
            canceled_ids.append(vhub._catalog_req_id)
            vhub.on_leave()
            app.processEvents()
            assert vhub._catalog_req_id == ""

        assert len(loader.calls) == 4
        # Late emissions from all 4 canceled requests must be completely inert.
        for old_id in canceled_ids:
            loader.loaded.emit(
                old_id,
                VhubCatalogPage(site_key="site_alpha", items=_make_vhub_items("site_alpha", "Ghost"), page=1),
            )
        app.processEvents()
        assert vhub.card_model.rowCount() == 0

        # Enter once more and let the request hang past controllable 70ms timeout -> must clear loading & offer retry!
        vhub.on_enter()
        app.processEvents()
        assert len(loader.calls) == 5
        hung_req = vhub._catalog_req_id
        assert hung_req != ""

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and vhub._catalog_req_id:
            app.processEvents()
            time.sleep(0.01)

        assert vhub._catalog_req_id == ""
        assert hung_req in loader.canceled
        assert vhub.body_stack.currentWidget() is vhub.empty_state
        visible_state_labels = [lbl.text() for lbl in vhub.state.findChildren(QLabel) if vhub.state.isVisible()]
        assert not any("正在载入" in t for t in visible_state_labels)
        retry_btns = [b for b in vhub.empty_state.findChildren(QPushButton) if not b.isHidden()]
        assert any("重试" in b.text() for b in retry_btns)
        _save_shot(vhub, "B18-vhub-timeout-retry.png", app)

        # Clicking the retry button starts exactly 1 new request, and completing it invokes set_items exactly once.
        set_items_count = 0
        orig_set_items = vhub.card_model.set_items

        def _spy_set_items(items):
            nonlocal set_items_count
            set_items_count += 1
            return orig_set_items(items)

        monkeypatch.setattr(vhub.card_model, "set_items", _spy_set_items)
        vhub.set_catalog_timeout_ms(25_000)
        retry_btns[0].click()
        app.processEvents()
        assert len(loader.calls) == 6
        retry_req = vhub._catalog_req_id
        loader.loaded.emit(
            retry_req,
            VhubCatalogPage(site_key="site_alpha", items=_make_vhub_items("site_alpha", "Recovered"), page=1),
        )
        app.processEvents()
        assert set_items_count == 1
        assert vhub.card_model.rowCount() == 3
    finally:
        vhub.shutdown()
        vhub.close()
        vhub.deleteLater()
        _flush_qt(app)


# --------------------------------------------------------------------------- B19: VHub strict query/source binding & cache provenance


def test_b19_cross_source_failure_disables_old_cards_shows_current_retry_and_matches_play_source(
    app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_offline_vhub_sources(monkeypatch)
    loader = _ControllableCatalogLoader()
    resolver = _ControllableStreamResolver()
    bridge = _StubPlayerBridge()

    vhub = VhubSection(
        catalog_loader=loader,
        stream_resolver=resolver,
        player_bridge=bridge,
    )
    try:
        vhub.resize(1120, 700)
        vhub.show()
        vhub.on_enter()
        app.processEvents()

        # 1) Populate Source A ("site_alpha") with cards.
        req_a = vhub._catalog_req_id
        loader.loaded.emit(
            req_a,
            VhubCatalogPage(site_key="site_alpha", items=_make_vhub_items("site_alpha", "Alpha"), page=1),
        )
        app.processEvents()
        assert vhub._current_key == "site_alpha"
        assert vhub.body_stack.currentWidget() is vhub.card_view
        assert vhub.card_model.rowCount() == 3

        # 2) Switch to Source B ("site_beta") and simulate B timeout/failure.
        vhub._select_source("site_beta", force_reload=True)
        app.processEvents()
        assert vhub._current_key == "site_beta"
        req_b_fail = vhub._catalog_req_id
        loader.failed.emit(req_b_fail, "连接超时")
        app.processEvents()

        # Source B stays highlighted, Source A cards are cleared & hidden, clicking cannot resolve Source A!
        assert vhub._current_key == "site_beta"
        assert vhub.body_stack.currentWidget() is vhub.empty_state
        assert vhub.card_model.rowCount() == 0
        vhub.card_view.clicked.emit(vhub.card_model.index(0, 0))
        app.processEvents()
        assert resolver.calls == []

        # EmptyState must clearly display current source ("乙站直连") and retry CTA for Source B.
        empty_texts = " ".join(lbl.text() for lbl in vhub.empty_state.findChildren(QLabel) if not lbl.isHidden())
        retry_btns = [b for b in vhub.empty_state.findChildren(QPushButton) if not b.isHidden()]
        assert "乙站直连" in empty_texts or any("乙站直连" in b.text() for b in retry_btns)
        assert any("重试" in b.text() for b in retry_btns)
        _save_shot(vhub, "B19-vhub-cross-source-retry.png", app)

        # 3) Retry Source B, load Source B cards, and verify clicking resolves strictly via Source B.
        retry_btns[0].click()
        app.processEvents()
        req_b_ok = vhub._catalog_req_id
        assert loader.calls[-1]["site_key"] == "site_beta"
        loader.loaded.emit(
            req_b_ok,
            VhubCatalogPage(site_key="site_beta", items=_make_vhub_items("site_beta", "Beta"), page=1),
        )
        app.processEvents()
        assert vhub.body_stack.currentWidget() is vhub.card_view
        assert vhub.card_model.rowCount() == 3

        # Attempt to pass a forged/stale Source A item while Source B is selected -> must be rejected!
        stale_a_item = _make_vhub_items("site_alpha", "ForgedA", count=1)[0]
        vhub._resolve_and_play(stale_a_item)
        app.processEvents()
        assert resolver.calls == []

        # Clicking the displayed Source B card resolves & plays strictly from Source B ("site_beta").
        vhub.card_view.clicked.emit(vhub.card_model.index(0, 0))
        app.processEvents()
        assert len(resolver.calls) == 1
        assert resolver.calls[0]["item_site"] == "site_beta"
        assert resolver.calls[0]["adapter_key"] == "site_beta"
        sreq = resolver.calls[0]["req_id"]
        resolver.resolved.emit(sreq, VhubStreamResult(url="https://site_beta.example.invalid/hls/1.m3u8"))
        app.processEvents()
        assert len(bridge.played) == 1
        assert bridge.played[0][0].site_key == "site_beta"
    finally:
        vhub.shutdown()
        vhub.close()
        vhub.deleteLater()
        _flush_qt(app)


def test_b19_four_transitions_late_failed_empty_matrix_and_cache_source_timestamp(
    app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_offline_vhub_sources(monkeypatch)
    loader = _ControllableCatalogLoader()
    resolver = _ControllableStreamResolver()
    bridge = _StubPlayerBridge()

    vhub = VhubSection(
        catalog_loader=loader,
        stream_resolver=resolver,
        player_bridge=bridge,
    )
    try:
        vhub.resize(1120, 700)
        vhub.show()

        def _seed_alpha_base() -> None:
            vhub._clear_catalog_cache()
            vhub._select_source("site_alpha", force_reload=True)
            app.processEvents()
            rid = vhub._catalog_req_id
            loader.loaded.emit(
                rid,
                VhubCatalogPage(
                    site_key="site_alpha",
                    items=_make_vhub_items("site_alpha", "SeedBase"),
                    page=1,
                    has_next=True,
                ),
            )
            app.processEvents()
            assert vhub.card_model.rowCount() == 3

        transitions = [
            ("source", lambda: vhub._select_source("site_beta", force_reload=True), "site_beta"),
            ("category", lambda: vhub._on_category_changed("cat_doc"), "site_alpha"),
            ("keyword", lambda: (vhub.search_edit.setText("量子"), vhub._on_search()), "site_alpha"),
            ("page", lambda: vhub._on_page(2), "site_alpha"),
        ]

        for kind, trigger, expected_site in transitions:
            # (a) Late response from previous request + mismatched site payload must never overwrite new query.
            _seed_alpha_base()
            vhub._on_refresh()
            app.processEvents()
            stale_req = vhub._catalog_req_id
            trigger()
            app.processEvents()
            active_req = vhub._catalog_req_id
            assert active_req != stale_req

            loader.loaded.emit(
                stale_req,
                VhubCatalogPage(site_key="site_alpha", items=_make_vhub_items("site_alpha", f"Late-{kind}"), page=1),
            )
            app.processEvents()
            assert vhub._catalog_req_id == active_req
            assert vhub.card_model.rowCount() == 0

            # Also verify a cross-source mis-tagged payload on active_req is rejected when site mismatches.
            wrong_site = "site_alpha" if expected_site == "site_beta" else "site_beta"
            if kind == "source":
                loader.loaded.emit(
                    active_req,
                    VhubCatalogPage(site_key=wrong_site, items=_make_vhub_items(wrong_site, "WrongSite"), page=1),
                )
                app.processEvents()
                assert vhub.card_model.rowCount() == 0

            # (b) Failure on uncached new query clears old cards and shows retry.
            _seed_alpha_base()
            trigger()
            app.processEvents()
            fail_req = vhub._catalog_req_id
            loader.failed.emit(fail_req, f"{kind} 请求失败")
            app.processEvents()
            assert vhub.card_model.rowCount() == 0
            assert vhub.body_stack.currentWidget() is vhub.empty_state

            # (c) Empty result on new query clears old cards and shows empty state.
            _seed_alpha_base()
            trigger()
            app.processEvents()
            empty_req = vhub._catalog_req_id
            loader.loaded.emit(empty_req, VhubCatalogPage(site_key=expected_site, items=(), page=vhub._page))
            app.processEvents()
            assert vhub.card_model.rowCount() == 0
            assert vhub.body_stack.currentWidget() is vhub.empty_state

        # Same-query cache hit must explicitly state both source name ("甲站直连") and timestamp (HH:MM:SS).
        _seed_alpha_base()
        vhub._on_page(2)
        app.processEvents()
        loader.loaded.emit(
            vhub._catalog_req_id,
            VhubCatalogPage(site_key="site_alpha", items=_make_vhub_items("site_alpha", "AlphaP2"), page=2),
        )
        app.processEvents()

        # Return to Page 1 -> SWR cache hit for (site_alpha, cat_new, 1, "").
        vhub._on_page(1)
        app.processEvents()
        assert vhub.body_stack.currentWidget() is vhub.card_view
        assert vhub.card_model.rowCount() == 3
        swr_text = vhub.state.label.text()
        assert "缓存" in swr_text
        assert "甲站直连" in swr_text
        assert re.search(r"\d{2}:\d{2}:\d{2}", swr_text) is not None

        # If background revalidation fails on that same cached query, keep cached cards and retain source+time+retry!
        loader.failed.emit(vhub._catalog_req_id, "网络抖动")
        app.processEvents()
        assert vhub.body_stack.currentWidget() is vhub.card_view
        assert vhub.card_model.rowCount() == 3
        fallback_text = vhub.state.label.text()
        assert "缓存" in fallback_text
        assert "甲站直连" in fallback_text
        assert re.search(r"\d{2}:\d{2}:\d{2}", fallback_text) is not None
        assert vhub.state.button.isVisible() is True
        _save_shot(vhub, "B19-vhub-cache-source-time.png", app)
    finally:
        vhub.shutdown()
        vhub.close()
        vhub.deleteLater()
        _flush_qt(app)

"""v0.38 电子书体验：书源、格式优先、可下载格式与筛选。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from cozone.core.aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from cozone.core.aggregation_sources import builtin_sources
from cozone.core.media_discovery import MediaCandidate
from cozone.engines.media_direct import _signature
from cozone.gui.ebook_workspace import EbookWorkspace


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class FakeController(QObject):
    search_finished = Signal(int, object)
    detail_finished = Signal(int, object, object)
    failed = Signal(int, str)

    def __init__(self, kind="ebooks"):
        super().__init__()
        self.kind, self.generation, self.calls = kind, 0, []
        self.provider_infos = (ProviderInfo("src", "测试书源", "ebooks"),)

    def search(self, query, **kwargs):
        self.generation += 1
        self.calls.append(("search", query))
        return self.generation

    def detail(self, item):
        self.generation += 1
        self.calls.append(("detail", item.key))
        return self.generation

    def cancel(self):
        self.generation += 1

    def close(self):
        pass


def _option(item, fmt, option_id, *, mime="", size=None, availability="public"):
    return DownloadOption(item.provider_id, item.item_id, option_id, title=f"book.{fmt}",
                          url=f"https://example.org/book.{fmt}", format=fmt, mime=mime,
                          size_bytes=size, availability=availability, source_url=item.source_url)


def _started(page, controller, items, query="三体"):
    page.query_edit.setText(query)
    page.search()
    generation = controller.generation
    provider_id = items[0].provider_id if items else "src"
    controller.search_finished.emit(generation, (SearchPage(provider_id, items=tuple(items)),))


def _menu_rows(page):
    return [(action.text(), action.isEnabled()) for action in page._menu.actions()]


def test_builtin_ebook_sources_are_live_public_catalogues_without_dead_shuge():
    rows = {row["id"]: row for row in builtin_sources("ebooks")}
    assert {"gutenberg", "standard_ebooks", "archive_books", "wikisource", "openstax_books"} <= set(rows)
    assert "shuge" not in rows
    assert all(rows[key]["status"] == "ready" for key in ("gutenberg", "standard_ebooks", "archive_books",
                                                          "wikisource", "openstax_books"))


def test_legal_junk_is_dropped_before_results_are_shown(app):
    controller = FakeController()
    page = EbookWorkspace(controller=controller, confirm_downloads=lambda selection: True)
    legal = CatalogItem("wikisource", "1", "ebooks", "某有限公司合同纠纷民事判决书")
    book = CatalogItem("wikisource", "2", "ebooks", "红楼梦")
    _started(page, controller, (legal, book), "红楼梦")
    assert page.results_table.rowCount() == 1
    assert page.results_table.item(0, 0).text() == "红楼梦"
    page.close_workspace()


def test_preferred_format_shows_only_that_format_and_downloads_it(app):
    controller = FakeController()
    emitted = []
    page = EbookWorkspace(controller=controller, confirm_downloads=lambda selection: True)
    page.download_requested.connect(emitted.append)
    book = CatalogItem("standard_ebooks", "b", "ebooks", "Pride and Prejudice", creators=("Jane Austen",))
    _started(page, controller, (book,), "Pride")
    epub = _option(book, "epub", "epub", mime="application/epub+zip", size=1024)
    pdf = _option(book, "pdf", "pdf", mime="application/pdf", size=2048)
    azw3 = _option(book, "azw3", "azw3", mime="application/x-mobipocket-ebook", size=3072)
    djvu = _option(book, "djvu", "djvu", mime="image/vnd.djvu", size=4096)
    page.download(book.key)
    controller.detail_finished.emit(controller.generation, book.key, (epub, pdf, azw3, djvu))
    assert _menu_rows(page) == [
        ("EPUB · 1.0 KB · 原始文件（推荐）", True), ("PDF · 2.0 KB · 原始文件", True),
        ("AZW3 · 3.0 KB · 原始文件", True), ("DJVU · 4.0 KB · 原始文件", True),
    ]
    page._menu_done(book.key)
    page.format_combo.setCurrentIndex(page.format_combo.findData("azw3"))
    page.download(book.key)
    controller.detail_finished.emit(controller.generation, book.key, (epub, pdf, azw3, djvu))
    assert emitted == [(book, azw3)]
    page.close_workspace()


def test_unsupported_or_protected_formats_stay_explained_not_selectable(app):
    controller = FakeController()
    page = EbookWorkspace(controller=controller, confirm_downloads=lambda selection: True)
    book = CatalogItem("src", "b", "ebooks", "三体")
    _started(page, controller, (book,))
    epub = _option(book, "epub", "epub", mime="application/epub+zip", size=1024)
    locked = _option(book, "epub", "locked", mime="application/epub+zip", availability="protected")
    page.download(book.key)
    controller.detail_finished.emit(controller.generation, book.key, (epub, locked))
    rows = _menu_rows(page)
    assert rows[0][0].startswith("EPUB · 1.0 KB") and rows[0][1]
    assert any("受版权保护" in text and not enabled for text, enabled in rows)
    page.close_workspace()


def test_kindle_and_djvu_prefixes_are_recognized_by_the_actual_download_engine():
    palm = b"Fixture".ljust(60, bytes(1)) + b"BOOKMOBI" + bytes(64)
    azw3 = MediaCandidate("https://example.org/book.azw3", "document", title="Book")
    mobi = MediaCandidate("https://example.org/book.mobi", "document", title="Book")
    djvu = MediaCandidate("https://example.org/book.djvu", "document", title="Book")
    assert _signature(azw3, palm) == ("document", ".azw3")
    assert _signature(mobi, palm) == ("document", ".mobi")
    assert _signature(djvu, b"AT&TFORM" + (24).to_bytes(4, "big") + b"DJVU" + bytes(16)) == ("document", ".djvu")

"""音乐/电子书简化页：搜索 → 按关联度排序的结果 → 行内下载（多个文件时列出音质/格式和条件）。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from cozone.core.aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from cozone.core.audio_quality import AudioQuality
from cozone.gui.ebook_workspace import EbookWorkspace
from cozone.gui.music_workspace import MusicWorkspace
from cozone.gui.simple_collection import relevance


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class FakeController(QObject):
    search_finished = Signal(int, object)
    detail_finished = Signal(int, object, object)
    failed = Signal(int, str)

    def __init__(self, kind):
        super().__init__()
        self.kind, self.generation, self.calls, self.closed = kind, 0, [], False
        self.provider_infos = (ProviderInfo("src", "测试来源", kind),)

    def search(self, query, **kwargs):
        self.generation += 1
        self.calls.append(("search", query, kwargs.get("provider_ids", ())))
        return self.generation

    def detail(self, item):
        self.generation += 1
        self.calls.append(("detail", item.key))
        return self.generation

    def cancel(self):
        self.generation += 1

    def close(self):
        self.closed = True


def _music(item_id, title, evidence=(), creators=("歌手",)):
    return CatalogItem("src", item_id, "music", title, creators=creators, duration=200, evidence=evidence)


def _option(item, option_id, fmt, *, mime, recording="", availability="public", title="", size=None,
            quality=None, original=True, note=""):
    url = f"https://files.example.org/{item.item_id}/{option_id}.{fmt}" if availability == "public" else ""
    return DownloadOption("src", item.item_id, option_id, title=title or item.title, format=fmt, mime=mime,
                          url=url, availability=availability, recording_id=recording, size_bytes=size,
                          quality=quality, is_original=original, note=note)


def _page(items):
    return SearchPage("src", items=tuple(items))


def _button(page, row=0):
    return page.results_table.cellWidget(row, page.results_table.columnCount() - 1)


def _menu_rows(page):
    return [(action.text(), action.isEnabled()) for action in page._menu.actions() if action.menu() is None]


def _started(page, controller, items, query="x"):
    page.query_edit.setText(query)
    page.search()
    controller.search_finished.emit(controller.generation, (_page(items),))


def test_single_file_downloads_with_one_click_and_paid_tracks_are_not_listed(app):
    controller = FakeController("music")
    confirmed, emitted = [], []
    page = MusicWorkspace(controller=controller, confirm_downloads=lambda sel: confirmed.append(sel) or True)
    page.download_requested.connect(emitted.append)
    free, paid = _music("1", "晴天"), _music("2", "晴天 付费", evidence=("source_fee:1",))
    _started(page, controller, (free, paid), "晴天")
    assert controller.calls == [("search", "晴天", ())]            # 不限定来源 = 搜索全部来源
    assert page.results_table.rowCount() == 1                       # 付费曲目不列出
    button = _button(page)
    assert button.text() == "下载" and button.isEnabled()
    button.click()
    assert controller.calls[-1] == ("detail", free.key) and button.text() == "读取中…"
    only = _option(free, "aac", "m4a", mime="audio/mp4", recording="r", size=6 * 1024 * 1024,
                   quality=AudioQuality(codec="aac", bitrate=192000, lossless=False))
    controller.detail_finished.emit(controller.generation, free.key, (only,))
    assert page._menu is None                                       # 只有一个文件：不弹选择
    assert confirmed == [((free, only),)] and emitted == [(free, only)]
    assert button.text() == "已加入" and not button.isEnabled()
    assert "M4A · 192kbps · 6.0 MB" in page.status_label.text()
    assert page.auto_confirm is True and page.lossless_only is False
    page.close_workspace()
    assert controller.closed


def test_several_qualities_open_a_menu_with_conditions_and_the_recommended_first(app):
    controller = FakeController("music")
    emitted = []
    page = MusicWorkspace(controller=controller, confirm_downloads=lambda sel: True)
    page.download_requested.connect(emitted.append)
    song = _music("1", "x")
    _started(page, controller, (song,))
    page.download(song.key)
    low = _option(song, "128", "mp3", mime="audio/mpeg", recording="r", size=3 * 1024 * 1024,
                  quality=AudioQuality(codec="mp3", bitrate=128000, sample_rate=44100, channels=2, lossless=False))
    high = _option(song, "320", "mp3", mime="audio/mpeg", recording="r", size=8 * 1024 * 1024,
                   quality=AudioQuality(codec="mp3", bitrate=320000, sample_rate=44100, channels=2, lossless=False))
    flac = _option(song, "flac", "flac", mime="audio/flac", recording="r", size=30 * 1024 * 1024,
                   quality=AudioQuality(codec="flac", bit_depth=16, sample_rate=44100, lossless=True))
    vip = _option(song, "hires", "flac", mime="audio/flac", recording="r", availability="needs_auth",
                  quality=AudioQuality(codec="flac", bit_depth=24, sample_rate=96000, lossless=True))
    controller.detail_finished.emit(controller.generation, song.key, (low, vip, high, flac))
    assert not emitted and _button(page).text() == "选择…"
    assert _menu_rows(page) == [
        ("FLAC · 无损 16bit/44.1kHz · 30.0 MB（推荐）", True),
        ("MP3 · 320kbps · 8.0 MB", True),
        ("MP3 · 128kbps · 3.0 MB", True),
        ("FLAC · 无损 24bit/96kHz — 需要登录或会员", False),
    ]
    page._menu.actions()[1].trigger()                               # 选 320k
    assert emitted == [(song, high)] and _button(page).text() == "已加入" and page._menu is None
    page.close_workspace()


def test_closing_the_menu_without_choosing_restores_the_button_and_reuses_the_list(app):
    controller = FakeController("music")
    emitted = []
    page = MusicWorkspace(controller=controller, confirm_downloads=lambda sel: True)
    page.download_requested.connect(emitted.append)
    song = _music("1", "x")
    _started(page, controller, (song,))
    page.download(song.key)
    a = _option(song, "a", "mp3", mime="audio/mpeg", recording="r")
    b = _option(song, "b", "ogg", mime="audio/ogg", recording="r")
    controller.detail_finished.emit(controller.generation, song.key, (a, b))
    page._menu.hide()
    app.processEvents()
    assert not emitted and _button(page).text() == "下载" and _button(page).isEnabled() and page._op == ""
    details = sum(call[0] == "detail" for call in controller.calls)
    _button(page).click()                                           # 再点：直接给出选项，不重新读取
    assert sum(call[0] == "detail" for call in controller.calls) == details and page._menu is not None
    page._menu.actions()[0].trigger()
    assert len(emitted) == 1
    page.close_workspace()


def test_unavailable_item_is_reported_on_the_row_and_failures_can_be_retried(app):
    controller = FakeController("music")
    emitted = []
    page = MusicWorkspace(controller=controller, confirm_downloads=lambda sel: True)
    page.download_requested.connect(emitted.append)
    item = _music("1", "x")
    _started(page, controller, (item,))
    page.download(item.key)
    controller.detail_finished.emit(controller.generation, item.key, (
        _option(item, "vip", "mp3", mime="audio/mpeg", availability="needs_auth"),))
    assert not emitted and _button(page).text() == "无法下载" and "登录" in _button(page).toolTip()
    other = _music("2", "x2")
    _started(page, controller, (other,))
    page.download(other.key)
    controller.failed.emit(controller.generation, "网络错误")
    assert _button(page).text() == "重试" and _button(page).isEnabled()
    page.close_workspace()


def test_album_offers_all_tracks_per_format_and_single_tracks(app):
    controller = FakeController("music")
    emitted = []
    page = MusicWorkspace(controller=controller, confirm_downloads=lambda sel: True)
    page.download_requested.connect(emitted.append)
    album = _music("a", "Album")
    _started(page, controller, (album,), "album")
    page.download(album.key)
    lossless = AudioQuality(codec="flac", bit_depth=16, sample_rate=44100, lossless=True)
    tracks = []
    for number, name in ((1, "disc1/01 First"), (2, "disc1/02 Second")):
        tracks.append(_option(album, f"f{number}", "flac", mime="audio/flac", recording=str(number),
                              title=name + ".flac", size=20 * 1024 * 1024, quality=lossless))
        tracks.append(_option(album, f"m{number}", "mp3", mime="audio/mpeg", recording=str(number),
                              title=name + ".mp3", size=5 * 1024 * 1024, original=False))
    controller.detail_finished.emit(controller.generation, album.key, tuple(tracks))
    top = [action for action in page._menu.actions()]
    assert [action.text() for action in top] == [
        "全部 2 首 · 最高可用音质 · 共 40.0 MB（推荐）", "全部 · 仅 FLAC（2 首 · 共 40.0 MB）",
        "全部 · 仅 MP3（2 首 · 共 10.0 MB）", "只下载其中一首"]
    assert [action.text() for action in top[3].menu().actions()] == [
        "01 First · FLAC · 无损 16bit/44.1kHz · 20.0 MB", "02 Second · FLAC · 无损 16bit/44.1kHz · 20.0 MB"]
    top[2].trigger()                                                # 全部 · 仅 MP3
    assert [pair[0].title for pair in emitted] == ["01 First - Album", "02 Second - Album"]
    assert [pair[1].option_id for pair in emitted] == ["m1", "m2"]
    # 只下载其中一首：文件同样按曲目命名
    other = _music("b", "Album B")
    _started(page, controller, (other,), "album")
    page.download(other.key)
    pair_of_tracks = (_option(other, "t1", "mp3", mime="audio/mpeg", recording="1", title="01 Intro.mp3"),
                      _option(other, "t2", "mp3", mime="audio/mpeg", recording="2", title="02 Outro.mp3"))
    controller.detail_finished.emit(controller.generation, other.key, pair_of_tracks)
    single = page._menu.actions()[-1].menu().actions()[1]
    assert single.text() == "02 Outro · MP3"
    single.trigger()
    assert emitted[-1][0].title == "02 Outro - Album B" and emitted[-1][1].option_id == "t2"
    page.close_workspace()


def test_ebook_lists_formats_original_first_and_explains_unsupported_ones(app):
    controller = FakeController("ebooks")
    emitted = []
    page = EbookWorkspace(controller=controller, confirm_downloads=lambda sel: True)
    page.download_requested.connect(emitted.append)
    unrelated = CatalogItem("src", "u", "ebooks", "西夏纪事本末")
    book = CatalogItem("src", "b", "ebooks", "三体", creators=("刘慈欣",), year="2008-01-01T00:00:00Z")
    _started(page, controller, (unrelated, book), "三体")
    assert page.results_table.item(0, 0).text() == "三体" and page.results_table.item(0, 2).text() == "2008"
    page.download(book.key)
    txt = _option(book, "txt", "txt", mime="text/plain", size=700 * 1024, original=False)
    pdf = _option(book, "pdf", "pdf", mime="application/pdf", size=4 * 1024 * 1024)
    epub = _option(book, "epub", "epub", mime="application/epub+zip", size=1024 * 1024)
    kindle = _option(book, "azw3", "azw3", mime="", availability="unavailable")
    locked = _option(book, "lcp", "epub", mime="application/epub+zip", availability="protected")
    controller.detail_finished.emit(controller.generation, book.key, (txt, pdf, kindle, epub, locked))
    assert _menu_rows(page) == [
        ("EPUB · 1.0 MB · 原始文件（推荐）", True), ("PDF · 4.0 MB · 原始文件", True),
        ("TXT · 700.0 KB · 来源转换", True), ("AZW3 — 当前不可下载", False), ("EPUB — 受版权保护", False)]
    page._menu.actions()[0].trigger()
    assert emitted == [(book, epub)]
    page.close_workspace()


def test_results_are_sorted_by_relevance_across_sources(app):
    controller = FakeController("music")
    page = MusicWorkspace(controller=controller, confirm_downloads=lambda sel: True)
    page.query_edit.setText("周杰伦 晴天")
    page.search()
    first = SearchPage("src", items=(
        _music("1", "晴天 (钢琴版)", creators=("某钢琴",)),
        _music("2", "周杰伦《晴天》翻唱", creators=("路人",)),
        _music("3", "无关的歌", creators=("别人",))))
    second = SearchPage("src", items=(
        _music("4", "周杰伦 - 晴天", creators=("上传者",)),
        _music("5", "晴天", creators=("周杰伦",))))
    controller.search_finished.emit(controller.generation, (first, second))
    titles = [page.results_table.item(row, 0).text() for row in range(page.results_table.rowCount())]
    assert titles == ["周杰伦 - 晴天", "晴天", "周杰伦《晴天》翻唱", "晴天 (钢琴版)", "无关的歌"]
    assert "按关联度排序" in page.status_label.text()
    page.close_workspace()


def test_relevance_prefers_exact_titles_and_tolerates_missing_spaces():
    exact = CatalogItem("src", "1", "ebooks", "三体")
    sequel = CatalogItem("src", "2", "ebooks", "三体II：黑暗森林")
    legal = CatalogItem("src", "3", "ebooks", "广州三体品牌管理咨询有限公司合同纠纷民事判决书")
    other = CatalogItem("src", "4", "ebooks", "西夏纪事本末")
    noise = EbookWorkspace.NOISE_WORDS
    scores = [relevance("三体", item, noise) for item in (exact, sequel, legal, other)]
    assert scores == sorted(scores, reverse=True) and scores[0] > scores[1] > scores[2] > scores[3]
    song = _music("1", "晴天", creators=("周杰伦",))
    cover = _music("2", "雨天", creators=("别人",))
    assert relevance("周杰伦晴天", song) > relevance("周杰伦晴天", cover) > 0 - 1


def test_all_usable_sources_are_switched_on_without_rewriting_the_store():
    from cozone.core.aggregation_sources import SourceRegistry, builtin_sources
    from cozone.gui.mw_collections import enable_all_sources

    stored = [dict(row) for row in builtin_sources()]
    for row in stored:
        if row["id"] in ("bilibili_music", "archive_books", "zlibrary"):
            row["enabled"] = False
        if row["id"] == "netease_music":
            row.update(enabled=False, deleted=True)
    before = [dict(row) for row in stored]
    live = enable_all_sources(stored)
    assert stored == before                                         # 原配置不被改写
    by_id = {row["id"]: row for row in live}
    assert all(row["enabled"] and not row["deleted"] for row in by_id.values())
    music = {provider.info.id for provider in SourceRegistry("music", sources=live).providers()}
    assert {"bilibili_music", "netease_music", "commons_music", "archive_music"} <= music
    books = {provider.info.id for provider in SourceRegistry("ebooks", sources=live).providers()}
    assert "zlibrary" in books                                      # 用户要求加入白名单


def test_saved_name_does_not_repeat_an_extension_already_in_the_title(tmp_path):
    from cozone.core.collection_admission import create_collection_spec
    from cozone.core.media_admission import candidate_from_spec
    from cozone.engines.media_direct import prepare_output

    item = CatalogItem("commons_music", "1", "music", "Bach Astier 15.flac")
    option = DownloadOption("commons_music", "1", "original", title=item.title, format="flac", mime="audio/flac",
                            url="https://upload.example.org/a.flac", availability="public", recording_id="1")
    spec = create_collection_spec(item, option, str(tmp_path), selected=True)
    name = prepare_output(spec, candidate_from_spec(spec)).name
    assert name.startswith("Bach Astier 15-") and name.endswith(".flac") and name.count(".flac") == 1


def test_txt_books_are_admitted_and_validated(tmp_path):
    from cozone.core.collection_intent import supports_collection_format
    from cozone.core.ebook_validation import validate_ebook_file

    assert supports_collection_format("ebooks", "txt")
    good = tmp_path / "book.txt"
    good.write_bytes(("第一章 科学边界\r\n" * 2000).encode("gb18030"))
    assert validate_ebook_file(good, "txt") == ".txt"
    html = tmp_path / "login.txt"
    html.write_bytes(b"<!DOCTYPE html><html><body>please sign in</body></html>")
    binary = tmp_path / "blob.txt"
    binary.write_bytes(bytes(range(256)) * 4)
    for bad in (html, binary):
        with pytest.raises(ValueError):
            validate_ebook_file(bad, "txt")

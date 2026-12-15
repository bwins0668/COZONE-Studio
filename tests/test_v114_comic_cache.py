"""COZONE Studio v1.1.4 offline tests: universal comic local caching across all 9+ online sources.

Strictly 100% offline:
- Zero network requests; synthetic fake ComicSource implementations only.
- Isolated app_dir via tmp_path and reset_shared_portal_cache_manager().
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import time
from types import SimpleNamespace
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication, QMenu

from cozone.core import comic_downloads as D
from cozone.core import settings as app_settings
from cozone.core.comic_models import (
    Chapter,
    ChapterPage,
    ComicDetail,
    ComicError,
    ComicItem,
    ComicPage,
    PageRef,
)
from cozone.core.comic_store import ComicStore
from cozone.core.db_cache_manager import (
    reset_shared_portal_cache_manager,
    shared_portal_cache_manager,
)
from cozone.gui.studio import comic_reader as cr_mod
from cozone.gui.studio import comic_section as cs_mod
from cozone.gui.studio import db_cache_drawer as drawer_mod
from cozone.gui.studio.comic_reader import ComicReader
from cozone.gui.studio.comic_section import ComicSection
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

MD_ID_1 = "11111111-2222-3333-4444-555555555551"
MD_CH_1 = "11111111-2222-3333-4444-555555555561"
MD_CH_2 = "11111111-2222-3333-4444-555555555562"
MD_CH_EXT = "11111111-2222-3333-4444-555555555563"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolate_env_and_theme(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    app_root = tmp_path / "appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(app_settings, "app_dir", lambda: app_root)
    reset_shared_portal_cache_manager()
    try:
        yield app_root
    finally:
        reset_shared_portal_cache_manager()
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=prev_reduced)
        _flush_qt(qapp)


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, timeout_s: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


def _make_img(w: int, h: int, color_hex: str, label: str = "", fmt: str = "PNG") -> bytes:
    img = QImage(w, h, QImage.Format_ARGB32)
    img.fill(QColor(color_hex))
    if label:
        p = QPainter(img)
        p.setPen(QColor("#ffffff"))
        f = QFont()
        f.setPointSize(16)
        f.setBold(True)
        p.setFont(f)
        p.drawText(img.rect(), Qt.AlignCenter, label)
        p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, fmt)
    buf.close()
    return bytes(ba)


def _wcag_ratio(fg: QColor, bg: QColor) -> float:
    l1 = cr_mod._relative_luminance(fg)
    l2 = cr_mod._relative_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


class _SchedStub:
    def __init__(self) -> None:
        self.specs: list = []

    def try_add(self, spec):
        self.specs.append(spec)
        return spec


class _FakeOnlineComicSource:
    """Offline ComicSource fake supporting all 9 online source keys with call logging."""

    online = True

    def __init__(
        self,
        key: str,
        title: str,
        *,
        reading: str = "single",
        right_to_left: bool = False,
        items: list[ComicItem] | None = None,
        chapters_by_comic: dict[str, list[Chapter]] | None = None,
        page_count: int = 3,
        image_fmt: str = "PNG",
    ) -> None:
        self.key = key
        self.title = title
        self.reading = reading
        self.right_to_left = right_to_left
        self.category = "latest" if key.startswith("mangadex") else "popular"
        self.languages = ("zh", "zh-hk", "en")
        self.merge_languages = False
        self.ratings = ("safe", "suggestive")
        self.feed_url = "https://opds.example.org/catalog" if key == "opds_pse" else ""
        self.fail: Exception | None = None
        self.calls: list[tuple] = []
        self.page_count = page_count
        self.image_fmt = image_fmt
        self.cover_bytes = _make_img(160, 220, "#334155", title[:8], fmt="PNG")
        self._page_payloads = [
            _make_img(260, 380, ("#1e3a8a", "#0f766e", "#7c2d12", "#4c1d95")[i % 4], f"{key} P{i + 1}", fmt=image_fmt)
            for i in range(max(1, page_count))
        ]
        default_id = MD_ID_1 if key in ("mangadex", "mangadex_zh") else (
            "fantasy/demo/101" if key == "webtoon" else f"{key}-comic-1"
        )
        self.items = items or [
            ComicItem(key, default_id, f"{title} 示例漫画", f"https://img.example.invalid/{key}/cover.png", "连载中"),
        ]
        if chapters_by_comic is not None:
            self.chapters_by_comic = chapters_by_comic
        elif key in ("mangadex", "mangadex_zh"):
            self.chapters_by_comic = {
                default_id: [
                    Chapter(MD_CH_1, "第 1 话 初章", "1", "zh", "示例组", page_count),
                    Chapter(MD_CH_2, "第 2 话 续篇", "2", "zh", "示例组", page_count),
                    Chapter(MD_CH_EXT, "第 3 话 外链", "3", "en", "", 0, "https://pub.example.invalid/3"),
                ]
            }
        elif key == "webtoon":
            self.chapters_by_comic = {
                default_id: [
                    Chapter(f"{default_id}#1", "第 1 话 启程", "1", "zh-hk", "", page_count),
                    Chapter(f"{default_id}#2", "第 2 话 迷雾", "2", "zh-hk", "", page_count),
                    Chapter(f"{default_id}#3", "第 3 话 转折", "3", "zh-hk", "", page_count),
                ]
            }
        else:
            self.chapters_by_comic = {
                default_id: [
                    Chapter(f"{default_id}#ch1", "第 1 话", "1", "zh", title, page_count),
                    Chapter(f"{default_id}#ch2", "第 2 话", "2", "zh", title, page_count),
                ]
            }

    def _check_fail(self) -> None:
        if self.fail is not None:
            raise self.fail

    def page_url(self, comic_id: str) -> str:
        return f"https://example.invalid/{self.key}/{comic_id}"

    def search(self, query: str, page: int, cancel) -> ComicPage:
        self.calls.append(("search", query, page))
        self._check_fail()
        return ComicPage(list(self.items), page, False, len(self.items))

    def detail(self, comic_id: str, cancel) -> ComicDetail:
        self.calls.append(("detail", comic_id))
        self._check_fail()
        item = next((i for i in self.items if i.id == comic_id), ComicItem(self.key, comic_id, f"{self.title} 作品"))
        return ComicDetail(item, f"{self.title} 简介", ("示例作者",), ("奇幻", "冒险"), self.page_url(comic_id))

    def chapters(self, comic_id: str, page: int, cancel) -> ChapterPage:
        self.calls.append(("chapters", comic_id, page))
        self._check_fail()
        chs = list(self.chapters_by_comic.get(comic_id, []))
        return ChapterPage(chs if page == 1 else [], page, False, len(chs))

    def pages(self, chapter_id: str, cancel) -> list[PageRef]:
        self.calls.append(("pages", chapter_id))
        self._check_fail()
        ext = "jpg" if self.image_fmt.upper() == "JPEG" else "png"
        return [PageRef(chapter_id, idx, f"p{idx + 1}.{ext}") for idx in range(len(self._page_payloads))]

    def read(self, page: PageRef, cancel) -> bytes:
        self.calls.append(("read", page.chapter_id, page.index))
        self._check_fail()
        if callable(cancel) and cancel():
            raise ComicError("已取消", "cancelled")
        return self._page_payloads[page.index % len(self._page_payloads)]

    def cover(self, url: str, cancel) -> bytes:
        self.calls.append(("cover", url))
        self._check_fail()
        return self.cover_bytes

    def close(self) -> None:
        pass


def _build_section(tmp_path: Path, *, width: int = 1040, height: int = 700):
    wt = _FakeOnlineComicSource("webtoon", "WEBTOON", reading="strip", image_fmt="JPEG")
    md = _FakeOnlineComicSource("mangadex", "MangaDex", reading="single", right_to_left=True, image_fmt="PNG")
    extras = {
        "mangadex_zh": _FakeOnlineComicSource("mangadex_zh", "MangaDex 中文", right_to_left=True),
        "archive_manga": _FakeOnlineComicSource("archive_manga", "Archive 日漫库", right_to_left=True),
        "archive_comics": _FakeOnlineComicSource("archive_comics", "Archive 欧美漫"),
        "peppercarrot": _FakeOnlineComicSource("peppercarrot", "小辣椒与胡萝卜", reading="strip"),
        "xkcd": _FakeOnlineComicSource("xkcd", "xkcd 极客条漫", reading="single"),
        "wikimedia_comics": _FakeOnlineComicSource("wikimedia_comics", "维基公版漫画"),
        "opds_pse": _FakeOnlineComicSource("opds_pse", "OPDS-PSE 漫库"),
    }
    sched = _SchedStub()
    host = SimpleNamespace(
        host=SimpleNamespace(
            sched=sched,
            s=SimpleNamespace(out_dir=str(tmp_path / "legacy_out"), proxy_for=lambda _p: None),
        )
    )
    store = ComicStore(tmp_path / "comic_db")
    sec = ComicSection(host=host, store=store, online=md, webtoon=wt, extra_sources=extras)
    sec.resize(width, height)
    sec.show()
    return sec, wt, md, extras, sched


# --------------------------------------------------------------------------- 1. Legacy contract + 9 sources visibility


def test_legacy_download_button_preserved_and_universal_cache_controls_visible_all_9_sources(
    qapp: QApplication, tmp_path: Path
) -> None:
    sec, wt, md, extras, sched = _build_section(tmp_path)
    try:
        all_sources = {"webtoon": wt, "mangadex": md, **extras}
        assert len(all_sources) == 9

        for key, src in all_sources.items():
            sec._open_item(src.items[0])
            assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() >= 1)
            assert sec.cache_local_button.isVisible() is True, f"cache_local_button hidden on {key}"
            assert sec.cache_dir_button.isVisible() is True, f"cache_dir_button hidden on {key}"
            assert sec.cache_queue_button.isVisible() is True, f"cache_queue_button hidden on {key}"
            if key in ("mangadex", "mangadex_zh"):
                assert sec.download_button.isVisible() is True, f"download_button must be visible on {key}"
            else:
                assert sec.download_button.isVisible() is False, f"download_button must be hidden on {key}"

        # Legacy MangaDex download_button still uses comic_downloads -> sched.specs
        sec._open_item(md.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 3)
        sec.list.selectAll()
        sec.download_button.click()
        assert [x.url for x in sched.specs] == [D.chapter_link(MD_CH_1), D.chapter_link(MD_CH_2)]
        assert D.state(sec.store, "webtoon/a/1#1") == D.State("none")

        # Pure local folder hides ALL online cache/download buttons
        local_dir = tmp_path / "local_book"
        local_dir.mkdir()
        (local_dir / "001.png").write_bytes(_make_img(180, 240, "#475569", "L1"))
        sec.add_local([str(local_dir)])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 1)
        assert sec.download_button.isVisible() is False
        assert sec.cache_local_button.isVisible() is False
        assert sec.cache_dir_button.isVisible() is False
        assert sec.cache_queue_button.isVisible() is False
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 2. Universal caching (.cbz & folder)


def test_universal_comic_cache_cbz_and_folder_across_webtoon_mangadex_xkcd_peppercarrot(
    qapp: QApplication, tmp_path: Path
) -> None:
    sec, wt, md, extras, _sched = _build_section(tmp_path)
    mgr = shared_portal_cache_manager()
    out_root = tmp_path / "portal_cache_root"
    mgr.update_settings(output_dir=str(out_root), comic_format="cbz", save_cover_sidecar=True)
    try:
        # 1) WEBTOON -> CBZ via default click (no row selected -> caches first uncached chapter)
        sec._open_item(wt.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 3)
        sec.list.clearSelection()
        sec.list.setCurrentItem(None)
        sec.cache_local_button.click()
        assert "已加入本地缓存 1 话" in sec.detail_state.label.text()

        wt_item_id = f"{wt.items[0].id}::{wt.items[0].id}#1"
        assert _wait_until(qapp, lambda: mgr.find_cached_path("comic", "webtoon", wt_item_id) is not None)
        wt_cbz = mgr.find_cached_path("comic", "webtoon", wt_item_id)
        assert wt_cbz is not None and wt_cbz.is_file() and wt_cbz.suffix.lower() == ".cbz"
        with zipfile.ZipFile(wt_cbz, "r") as zf:
            assert zf.testzip() is None
            names = sorted(zf.namelist())
            assert names == ["001.jpg", "002.jpg", "003.jpg"]
        assert _wait_until(qapp, lambda: "已缓存" in sec.list.item(0).text())
        assert D.state(sec.store, f"{wt.items[0].id}#1") == D.State("none")

        # Clicking again with no selection picks next uncached chapter (#2)
        sec.list.clearSelection()
        sec.list.setCurrentItem(None)
        sec.cache_local_button.click()
        wt_item_id2 = f"{wt.items[0].id}::{wt.items[0].id}#2"
        assert _wait_until(qapp, lambda: mgr.find_cached_path("comic", "webtoon", wt_item_id2) is not None)
        assert _wait_until(qapp, lambda: "已缓存" in sec.list.item(1).text())

        # 2) Switch to folder format -> cache MangaDex (multi-selected), xkcd, and peppercarrot
        mgr.update_settings(comic_format="folder")

        sec._open_item(md.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 3)
        sec.list.selectAll()
        sec.cache_local_button.click()
        assert "已加入本地缓存 2 话" in sec.detail_state.label.text()
        assert "1 话只能在原站看" in sec.detail_state.label.text()
        md_id1 = f"{MD_ID_1}::{MD_CH_1}"
        md_id2 = f"{MD_ID_1}::{MD_CH_2}"
        assert _wait_until(
            qapp,
            lambda: (
                mgr.find_cached_path("comic", "mangadex", md_id1) is not None
                and mgr.find_cached_path("comic", "mangadex", md_id2) is not None
            ),
        )
        md_dir = mgr.find_cached_path("comic", "mangadex", md_id1)
        assert md_dir is not None and md_dir.is_dir()
        assert sorted(p.name for p in md_dir.iterdir() if p.is_file()) == ["001.png", "002.png", "003.png"]
        assert _wait_until(qapp, lambda: "已缓存" in sec.list.item(0).text() and "已缓存" in sec.list.item(1).text())

        for extra_key in ("xkcd", "peppercarrot"):
            src = extras[extra_key]
            sec._open_item(src.items[0])
            assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 2)
            sec.list.item(0).setSelected(True)
            sec.cache_local_button.click()
            cid = f"{src.items[0].id}::{src.items[0].id}#ch1"
            assert _wait_until(qapp, lambda: mgr.find_cached_path("comic", extra_key, cid) is not None)
            out_dir = mgr.find_cached_path("comic", extra_key, cid)
            assert out_dir is not None and out_dir.is_dir()
            assert len(list(out_dir.glob("*.png"))) == 3
            assert _wait_until(qapp, lambda: "已缓存" in sec.list.item(0).text())

        # 3) Verify page_fetcher progress reporting & cancellation between pages
        progress_seen: list[tuple[int, int]] = []
        cancel_after_one = [False]
        wt.calls.clear()
        fetcher = sec._build_page_fetcher("webtoon", f"{wt.items[0].id}#3")

        def _on_prog(done: int, total: int, *_extra) -> None:
            progress_seen.append((done, total))
            if done >= 1:
                cancel_after_one[0] = True

        cancelled_pages = fetcher(_on_prog, lambda: cancel_after_one[0])
        assert cancelled_pages == []
        assert (0, 3) in progress_seen and (1, 3) in progress_seen
        read_calls = [c for c in wt.calls if c[0] == "read"]
        assert len(read_calls) == 1
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. 100% Offline reading (CBZ & folder)


def test_offline_reading_cbz_and_folder_zero_network_in_open_chapter_and_open_cached_item(
    qapp: QApplication, tmp_path: Path
) -> None:
    sec, wt, _md, extras, _sched = _build_section(tmp_path)
    mgr = shared_portal_cache_manager()
    mgr.update_settings(output_dir=str(tmp_path / "offline_cache"), comic_format="cbz")
    try:
        # Cache WEBTOON ch1 as .cbz
        sec._open_item(wt.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 3)
        sec.list.item(0).setSelected(True)
        sec.cache_local_button.click()
        wt_cid = f"{wt.items[0].id}::{wt.items[0].id}#1"
        assert _wait_until(qapp, lambda: mgr.find_cached_path("comic", "webtoon", wt_cid) is not None)
        wt_cbz = mgr.find_cached_path("comic", "webtoon", wt_cid)
        assert wt_cbz is not None and wt_cbz.suffix.lower() == ".cbz"

        # Cache xkcd ch1 as folder
        mgr.update_settings(comic_format="folder")
        xkcd_src = extras["xkcd"]
        sec._open_item(xkcd_src.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 2)
        sec.list.item(0).setSelected(True)
        sec.cache_local_button.click()
        xkcd_cid = f"{xkcd_src.items[0].id}::{xkcd_src.items[0].id}#ch1"
        assert _wait_until(qapp, lambda: mgr.find_cached_path("comic", "xkcd", xkcd_cid) is not None)
        xkcd_dir = mgr.find_cached_path("comic", "xkcd", xkcd_cid)
        assert xkcd_dir is not None and xkcd_dir.is_dir()

        # Go 100% offline!
        wt.fail = ComicError("网络连接失败，可检查网络或代理后重试")
        xkcd_src.fail = ComicError("网络连接失败，可检查网络或代理后重试")

        # Open WEBTOON detail offline -> _offline_chapters populates cached chapter with badge
        sec._open_item(wt.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None)
        assert sec.list.count() == 1
        assert "已缓存" in sec.list.item(0).text()

        # Open cached CBZ via _open_chapter -> ZERO network calls to webtoon!
        wt.calls.clear()
        sec._open_chapter_from_list(sec.list.item(0).data(cs_mod._DATA))
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader)
        assert _wait_until(qapp, lambda: sec.reader.canvas.cached_pixmap(0) is not None)
        assert wt.calls == []
        assert sec._reading_local is True
        assert sec.reader.cache_chapter_btn.isVisible() is True
        assert sec.reader.cache_chapter_btn.text() == "已缓存"

        # Save progress at page 2 and resume offline via read_button -> ZERO network calls!
        sec.reader.canvas.goto(1)
        sec.reader.flush()
        sec._close_reader()
        wt.calls.clear()
        sec.read_button.click()
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader)
        assert sec.reader.canvas.current == 1
        assert wt.calls == []

        # Direct open_cached_item (PortalCacheDialog "阅读" button) for BOTH .cbz AND folder -> ZERO network!
        sec._close_reader()
        sec._back_to_browse()
        wt.calls.clear()
        xkcd_src.calls.clear()

        assert sec.open_cached_item("webtoon", wt_cid, str(wt_cbz)) is True
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader)
        assert _wait_until(qapp, lambda: sec.reader.canvas.cached_pixmap(0) is not None)
        assert wt.calls == []

        assert sec.open_cached_item("xkcd", xkcd_cid, str(xkcd_dir)) is True
        assert _wait_until(
            qapp,
            lambda: (
                sec.stack.currentWidget() is sec.reader
                and sec._item is not None
                and sec._item.source == "xkcd"
                and sec.reader.canvas.cached_pixmap(0) is not None
            ),
        )
        assert xkcd_src.calls == []
        assert sec.reader.cache_chapter_btn.text() == "已缓存"
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Context menu, custom dir & cleanup


def test_chapter_context_menu_custom_dir_buttons_and_zero_leaked_popups_or_listeners(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sec, wt, _md, _extras, _sched = _build_section(tmp_path)
    mgr = shared_portal_cache_manager()
    default_dir = tmp_path / "default_cache"
    custom_dir = tmp_path / "one_off_custom_cache"
    mgr.update_settings(output_dir=str(default_dir), comic_format="cbz")
    try:
        sec._open_item(wt.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 3)
        ch0 = sec.list.item(0).data(cs_mod._DATA)

        # Menu before caching
        menu_before = sec._build_chapter_menu(ch0)
        labels_before = [a.text() for a in menu_before.actions() if not a.isSeparator()]
        assert "开始阅读" in labels_before
        assert "缓存本章到本地" in labels_before
        assert "选择目录并缓存…" in labels_before
        assert "缓存全部章节" in labels_before
        assert "打开缓存管理" in labels_before
        assert "打开所在目录" not in labels_before
        menu_before.deleteLater()

        # Trigger "选择目录并缓存…" -> persist=False custom dir, manager default dir unchanged
        pick_calls: list[dict] = []

        def _fake_pick(parent=None, manager=None, *, title="", persist=True):
            pick_calls.append({"title": title, "persist": persist})
            if persist:
                if manager is not None:
                    manager.update_settings(output_dir=str(tmp_path / "picked_default"))
                return str(tmp_path / "picked_default")
            return str(custom_dir)

        dialog_calls: list[str] = []
        opened_paths: list[str] = []
        monkeypatch.setattr(drawer_mod, "pick_portal_cache_directory", _fake_pick)
        monkeypatch.setattr(
            drawer_mod,
            "open_portal_cache_dialog",
            lambda parent=None, manager=None, *, section_key="": dialog_calls.append(section_key) or None,
        )
        monkeypatch.setattr(drawer_mod, "open_path_in_explorer", lambda p: opened_paths.append(str(p)) or True)

        sec._cache_chapters_to_custom_dir([ch0])
        assert pick_calls[-1]["persist"] is False
        assert Path(mgr.get_settings().output_dir) == default_dir
        wt_cid = f"{wt.items[0].id}::{ch0.id}"
        assert _wait_until(qapp, lambda: mgr.find_cached_path("comic", "webtoon", wt_cid) is not None)
        out_path = mgr.find_cached_path("comic", "webtoon", wt_cid)
        assert out_path is not None and custom_dir in out_path.parents

        # Menu after caching shows "离线阅读" and "打开所在目录"
        menu_after = sec._build_chapter_menu(ch0)
        actions_after = {a.text(): a for a in menu_after.actions() if not a.isSeparator()}
        assert "离线阅读" in actions_after
        assert "打开所在目录" in actions_after
        actions_after["打开所在目录"].trigger()
        assert opened_paths == [str(out_path)]
        menu_after.deleteLater()

        # Action bar buttons wire to pick_portal_cache_directory(persist=True) and open_portal_cache_dialog("comic")
        sec.cache_dir_button.click()
        assert pick_calls[-1]["persist"] is True
        sec.cache_queue_button.click()
        assert dialog_calls == ["comic"]

        # Context menu tracking cleanup on on_leave / hideEvent / shutdown
        live_menu = sec._build_chapter_menu(ch0)
        sec._ctx_menu = live_menu
        live_menu.show()
        qapp.processEvents()
        assert live_menu.isVisible() is True
        sec.on_leave()
        _flush_qt(qapp)
        assert sec._ctx_menu is None
        assert [w for w in qapp.topLevelWidgets() if isinstance(w, QMenu) and w.isVisible()] == []

        live_menu2 = sec._build_chapter_menu(ch0)
        sec._ctx_menu = live_menu2
        live_menu2.show()
        qapp.processEvents()
        assert live_menu2.isVisible() is True
        sec.hide()
        _flush_qt(qapp)
        assert sec._ctx_menu is None
        assert [w for w in qapp.topLevelWidgets() if isinstance(w, QMenu) and w.isVisible()] == []
        sec.show()
        qapp.processEvents()

        # >50 chapter batch cache requires confirmation via _confirm_cache
        many_chapters = [Chapter(f"{wt.items[0].id}#{i}", f"第 {i} 话", str(i), "zh-hk") for i in range(1, 55)]
        asked_n: list[int] = []
        monkeypatch.setattr(sec, "_confirm_cache", lambda n: asked_n.append(n) or False)
        queued_n, _cached_n, _in_q, _ext_n = sec._enqueue_chapters_to_cache(many_chapters)
        assert asked_n == [54] and queued_n == 0

        # Missing cached path returns False cleanly without crashing
        assert sec.open_cached_item("webtoon", "missing::ch", str(tmp_path / "does_not_exist.cbz")) is False
        assert "不存在" in sec.detail_state.label.text() or "移动" in sec.detail_state.label.text()

        # Listener unbinds cleanly on shutdown; subsequent manager events cause 0 errors
        assert sec._unbind_cache_listener is not None
        sec.shutdown()
        assert sec._unbind_cache_listener is None
        mgr.update_settings(comic_format="folder")
        qapp.processEvents()
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


def test_portal_cache_dialog_read_button_opens_cached_cbz_in_comic_reader(
    qapp: QApplication, tmp_path: Path
) -> None:
    sec, wt, _md, _extras, _sched = _build_section(tmp_path)
    mgr = shared_portal_cache_manager()
    mgr.update_settings(output_dir=str(tmp_path / "dlg_cache"), comic_format="cbz")
    dlg = None
    try:
        sec._open_item(wt.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 3)
        sec.list.item(0).setSelected(True)
        sec.cache_local_button.click()
        wt_cid = f"{wt.items[0].id}::{wt.items[0].id}#1"
        assert _wait_until(qapp, lambda: mgr.find_cached_path("comic", "webtoon", wt_cid) is not None)

        # Go offline and open PortalCacheDialog filtered to comic
        wt.fail = ComicError("网络连接失败")
        wt.calls.clear()
        sec._back_to_browse()
        dlg = drawer_mod.PortalCacheDialog(manager=mgr, parent=sec)
        dlg.open_item_requested.connect(sec._on_cache_dialog_open_item)
        dlg.set_section_filter("comic")
        dlg.refresh_now()
        qapp.processEvents()

        open_btns = [b for b in dlg.findChildren(cs_mod.QPushButton) if b.objectName() == "dbCacheRowOpenBtn"]
        assert len(open_btns) == 1 and open_btns[0].text() == "阅读"
        open_btns[0].click()
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader)
        assert _wait_until(qapp, lambda: sec.reader.canvas.cached_pixmap(0) is not None)
        assert wt.calls == []
        assert sec.reader.cache_chapter_btn.text() == "已缓存"
    finally:
        if dlg is not None:
            dlg.shutdown()
            dlg.close()
            dlg.deleteLater()
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 5. ComicReader button & 4-theme WCAG


def test_comic_reader_cache_button_signal_section_integration_and_4_theme_wcag(
    qapp: QApplication, tmp_path: Path
) -> None:
    # 1) Standalone ComicReader signal & state transitions + WCAG >= 4.5:1 across all 4 themes
    reader_src = Path(cr_mod.__file__).read_text(encoding="utf-8")
    assert re.findall(r"""["']#[0-9a-fA-F]{3,8}["']""", reader_src) == []

    reader = ComicReader()
    reader.resize(1040, 680)
    reader.show()
    emitted: list[int] = []
    reader.cache_chapter_requested.connect(lambda: emitted.append(1))
    try:
        assert reader.cache_chapter_btn.objectName() == "comicReaderCacheBtn"
        assert reader.cache_chapter_btn.text() == "缓存本章"
        assert len(re.sub(r"\s+", "", reader.cache_chapter_btn.toolTip())) <= 20
        reader.cache_chapter_btn.click()
        assert emitted == [1]

        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            qapp.processEvents()
            qss = reader.bar.styleSheet()
            assert "#comicReaderCacheBtn" in qss
            surface_bg = studio_theme.color("surface")
            ok_bg = studio_theme.color("ok_bg")
            m_idle = re.search(
                r"#comicReaderBar QPushButton#comicReaderCacheBtn\s*\{[^}]*color\s*:\s*(#[0-9a-fA-F]{6})",
                qss,
            )
            m_cached = re.search(
                r"#comicReaderBar QPushButton#comicReaderCacheBtn\[cacheState='cached'\]\s*\{[^}]*color\s*:\s*(#[0-9a-fA-F]{6})",
                qss,
            )
            assert m_idle is not None and m_cached is not None
            assert _wcag_ratio(QColor(m_idle.group(1)), surface_bg) >= 4.5
            assert _wcag_ratio(QColor(m_cached.group(1)), ok_bg) >= 4.5

        reader.set_cache_state(available=False)
        assert reader.cache_chapter_btn.isVisible() is False
        assert reader.cache_chapter_btn.isEnabled() is False

        reader.set_cache_state(available=True, cached=True)
        assert reader.cache_chapter_btn.isVisible() is True
        assert reader.cache_chapter_btn.text() == "已缓存"
    finally:
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)

    # 2) Wired inside ComicSection: clicking "缓存本章" caches active chapter and flips button to "已缓存"
    sec, wt, _md, _extras, _sched = _build_section(tmp_path)
    mgr = shared_portal_cache_manager()
    mgr.update_settings(output_dir=str(tmp_path / "reader_cache"), comic_format="cbz")
    try:
        sec._open_item(wt.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 3)
        sec._open_chapter_from_list(sec.list.item(0).data(cs_mod._DATA))
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader)
        assert sec.reader.cache_chapter_btn.isVisible() is True
        assert sec.reader.cache_chapter_btn.text() == "缓存本章"

        sec.reader.cache_chapter_btn.click()
        assert sec.reader.notice.isVisible() is True
        wt_cid = f"{wt.items[0].id}::{wt.items[0].id}#1"
        assert _wait_until(qapp, lambda: mgr.find_cached_path("comic", "webtoon", wt_cid) is not None)
        assert _wait_until(qapp, lambda: sec.reader.cache_chapter_btn.text() == "已缓存")

        # Pure local book hides "缓存本章" in ComicReader
        local_dir = tmp_path / "local_comic_reader"
        local_dir.mkdir()
        (local_dir / "001.png").write_bytes(_make_img(200, 300, "#334155", "Local"))
        sec._close_reader()
        sec._back_to_browse()
        sec.add_local([str(local_dir)])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 1)
        sec.read_button.click()
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader)
        assert sec.reader.cache_chapter_btn.isVisible() is False
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 6. Visual proof screenshots (obsidian & alabaster)


def test_capture_v114_comic_cache_obsidian_and_alabaster_screenshots(
    qapp: QApplication, tmp_path: Path
) -> None:
    capture = os.environ.get("V114_CAPTURE_SCREENS") == "1"
    out_dirs = [Path(r"D:\cozone-build\verify-114\screens")] if capture else [tmp_path / "screens"]
    extra_dir = os.environ.get("V114_EXTRA_SCREENS_DIR", "").strip()
    if extra_dir:
        out_dirs.append(Path(extra_dir))
    for d in out_dirs:
        d.mkdir(parents=True, exist_ok=True)

    sec, wt, _md, _extras, _sched = _build_section(tmp_path, width=1080, height=700)
    mgr = shared_portal_cache_manager()
    mgr.update_settings(output_dir=str(tmp_path / "screen_cache"), comic_format="cbz")
    try:
        # Cache chapter 1 so "已缓存" badge is live in the detail view
        sec._open_item(wt.items[0])
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 3)
        sec.list.item(0).setSelected(True)
        sec.cache_local_button.click()
        wt_cid = f"{wt.items[0].id}::{wt.items[0].id}#1"
        assert _wait_until(qapp, lambda: mgr.find_cached_path("comic", "webtoon", wt_cid) is not None)
        assert _wait_until(qapp, lambda: "已缓存" in sec.list.item(0).text())

        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            qapp.processEvents()

            # 1) ComicSection detail view showing "缓存到本地" + "已缓存" chapter badge
            sec.stack.setCurrentIndex(1)
            sec._refresh_states()
            qapp.processEvents()
            pix_detail = sec.grab()
            assert not pix_detail.isNull()
            for d in out_dirs:
                assert pix_detail.save(str(d / f"v114_comic_detail_{theme_name}.png"), "PNG")

            # 2) ComicReader showing "缓存本章" (chapter 2 uncached)
            ch2 = sec.list.item(1).data(cs_mod._DATA)
            sec._open_chapter_from_list(ch2)
            assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader)
            assert _wait_until(qapp, lambda: sec.reader.canvas.cached_pixmap(0) is not None)
            qapp.processEvents()
            assert sec.reader.cache_chapter_btn.text() == "缓存本章"
            pix_reader = sec.grab()
            assert not pix_reader.isNull()
            for d in out_dirs:
                assert pix_reader.save(str(d / f"v114_comic_reader_{theme_name}.png"), "PNG")
            sec._close_reader()
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)

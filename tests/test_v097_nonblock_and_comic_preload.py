"""COZONE v0.97.0 adaptive split theater, comic O(1) cover index & silent preload, and non-blocking hygiene gate tests.

Strictly 100% offline: zero public network requests, all env/app_dir isolated under ``tmp_path``,
synthetic fixture keys/URLs only, and deterministic teardown with ``reset_media_focus_for_tests()``.
"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QCoreApplication,
    QEvent,
    QIODevice,
    QObject,
    QRect,
    QSettings,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem, QWidget


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate env paths & app_dir() under tmp_path, and always reset focus state on teardown."""
    from cozone.core import db_credentials, settings
    from cozone.gui.studio.media_focus import reset_media_focus_for_tests

    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    for mod_name in (
        "cozone.gui.studio.window",
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.page_cinema",
        "cozone.gui.studio.page_control_center",
        "cozone.gui.studio.page_library",
        "cozone.gui.studio.vhub_browser",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


def _make_png_bytes(w: int = 64, h: int = 64, color: str = "#3b82f6") -> bytes:
    img = QImage(w, h, QImage.Format_ARGB32)
    img.fill(QColor(color))
    buf = QByteArray()
    qbuf = QBuffer(buf)
    qbuf.open(QIODevice.WriteOnly)
    img.save(qbuf, "PNG")
    qbuf.close()
    return bytes(buf.data())


class _FakeMp(QObject):
    """Offline in-memory QMediaPlayer stand-in for docked portal player tests."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 3_600_000
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.PlayingState

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))
        self.positionChanged.emit(self.pos)

    def duration(self) -> int:
        return self.dur

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self.rate = float(rate)

    def playbackRate(self) -> float:  # noqa: N802
        return self.rate

    def play(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.pos = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.playbackStateChanged.emit(self._state)

    def setSource(self, _url) -> None:  # noqa: N802
        pass

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


class _FakeStudio(QWidget):
    """Minimal central-surface host for DbPortalOverlay."""

    def __init__(self, width: int = 1280, height: int = 820) -> None:
        super().__init__()
        self._central = QWidget(self)
        self.resize(width, height)
        self._central.resize(width, height)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._central.setGeometry(0, 0, self.width(), self.height())


# --------------------------------------------------------------------------- 1. DbPortalOverlay Adaptive Split Theater


def test_db_portal_adaptive_split_theater_preserves_ratios_and_switches_orientation(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docked theater preserves dragged splitter ratios across resizes and switches H/V at 980px."""
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.javdb_models import JavdbStreamCandidate
    from cozone.gui.studio import db_portal
    from cozone.gui.studio.db_section import DbSectionPage, DbSectionProvider, register_db_section, reset_db_sections
    from cozone.gui.studio.javdb_player_host import _IsolatedCinemaPlayer
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow

    assert db_portal.THEATER_VERTICAL_BREAKPOINT == 980

    def _play_episode(self, item, route, ep, *, resume_ms=0, headers=None, **_kw) -> bool:
        _ = headers
        if self._mp is None:
            self._mp = _FakeMp(self)
        self._cur_item = item
        self._cur_route = route
        self._cur_episode = ep
        self._playback_generation += 1
        self._dur_ms = self._mp.dur
        self._mp.pos = int(resume_ms or 0)
        self._mp.play()
        self.playback_generation_changed.emit(self._playback_generation)
        return True

    monkeypatch.setattr(_IsolatedCinemaPlayer, "play_episode", _play_episode)

    reset_db_sections()
    register_db_section(DbSectionProvider(key="stub", title="STUB", order=1, factory=lambda _p: DbSectionPage()))

    studio = _FakeStudio(1280, 820)
    studio.show()
    portal = db_portal.open_portal(studio)
    win = JavdbPlayerWindow(lambda: None, parent_window=studio)
    try:
        qapp.processEvents()
        item = CinemaItem(
            key="split-1",
            title="DEMO-501 分屏测试",
            source_id="portal",
            source_name="Portal",
            vod_id="split-1",
            remarks="DEMO-501 · 60 分钟",
        )
        cand = JavdbStreamCandidate(
            url="https://fixture-portal.example/split/index.m3u8",
            label="线路 1",
            kind="full",
            quality="1080p",
        )
        assert win.play(item, [cand], headers_for=lambda _u: {}) is True
        assert portal.dock_player_window(win) is True
        qapp.processEvents()

        # Wide initial state (>= 980px): horizontal split with default 0.62 ratio.
        assert portal.body_splitter.orientation() == Qt.Horizontal
        assert portal._theater_h_ratio == pytest.approx(0.62, abs=0.01)

        # Simulate user dragging horizontal splitter to ~0.44.
        portal.body_splitter.setSizes([560, 716])
        portal.body_splitter.splitterMoved.emit(560, 1)
        qapp.processEvents()
        dragged_h = portal._theater_h_ratio
        assert 0.40 <= dragged_h <= 0.48
        assert abs(dragged_h - 0.62) > 0.12

        # Subsequent wide resizeEvent calls MUST preserve user-dragged ratio (not reset to 0.62).
        for w, h in ((1440, 860), (1140, 780)):
            studio.resize(w, h)
            qapp.processEvents()
            assert portal.body_splitter.orientation() == Qt.Horizontal
            assert portal._theater_h_ratio == pytest.approx(dragged_h, abs=0.01)
            sizes = portal.body_splitter.sizes()
            assert sum(sizes) > 0
            actual_ratio = sizes[0] / sum(sizes)
            assert actual_ratio == pytest.approx(dragged_h, abs=0.04)

        # Resizing width < 980px switches orientation to Qt.Vertical.
        studio.resize(900, 780)
        qapp.processEvents()
        assert portal.body_splitter.orientation() == Qt.Vertical
        assert portal._theater_h_ratio == pytest.approx(dragged_h, abs=0.01)

        # Drag vertical splitter to ~0.38 and verify narrow resize remembers vertical ratio.
        portal.body_splitter.setSizes([270, 440])
        portal.body_splitter.splitterMoved.emit(270, 1)
        qapp.processEvents()
        dragged_v = portal._theater_v_ratio
        assert 0.34 <= dragged_v <= 0.42

        studio.resize(860, 760)
        qapp.processEvents()
        assert portal.body_splitter.orientation() == Qt.Vertical
        assert portal._theater_v_ratio == pytest.approx(dragged_v, abs=0.01)

        # Resizing width back >= 980px restores Qt.Horizontal and retains remembered horizontal ratio!
        studio.resize(1300, 820)
        qapp.processEvents()
        assert portal.body_splitter.orientation() == Qt.Horizontal
        assert portal._theater_h_ratio == pytest.approx(dragged_h, abs=0.01)
        sizes_restored = portal.body_splitter.sizes()
        assert sizes_restored[0] / sum(sizes_restored) == pytest.approx(dragged_h, abs=0.04)

        # Going narrow again (< 980px) retains remembered vertical ratio!
        studio.resize(920, 780)
        qapp.processEvents()
        assert portal.body_splitter.orientation() == Qt.Vertical
        assert portal._theater_v_ratio == pytest.approx(dragged_v, abs=0.01)
    finally:
        win.shutdown()
        db_portal.close_portal(studio)
        studio.close()
        studio.deleteLater()
        reset_db_sections()
        db_portal.register_default_db_sections()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 2. ComicSection O(1) cover index & preload


class _FakeComicSource:
    """Offline comic source supporting multiple books, external chapters, and page-call counting."""

    key = "webtoon"
    title = "测试漫画源"
    reading = "single"
    right_to_left = False
    category = "today"

    def __init__(self, *, cover_count: int = 120) -> None:
        self._cover_count = cover_count
        self.pages_calls: list[str] = []
        self._png = _make_png_bytes(48, 64, "#22c55e")
        self._books = {
            "book-1": [
                ("ch-1", "第 1 话", "1", "", 6),
                ("ch-locked", "第 2 话（外链锁定）", "2", "https://fixture-comic.example/locked/2", 0),
                ("ch-3", "第 3 话", "3", "", 5),
                ("ch-4", "第 4 话", "4", "", 4),
            ],
            "book-2": [
                ("b2-ch-1", "第二部 第 1 话", "1", "", 4),
                ("b2-ch-2", "第二部 第 2 话", "2", "", 4),
            ],
        }

    def search(self, query: str, page: int, _cancel):
        from cozone.core.comic_models import ComicItem, ComicPage

        _ = query
        items = [
            ComicItem(
                self.key,
                f"book-{i}",
                f"测试漫画 {i}",
                f"https://fixture-comic.example/cover/{'shared' if i in (1, 2) else i}.png",
            )
            for i in range(1, self._cover_count + 1)
        ]
        return ComicPage(items, page, False, len(items))

    def detail(self, book_id: str, _cancel):
        from cozone.core.comic_models import ComicDetail, ComicItem

        return ComicDetail(
            ComicItem(self.key, book_id, f"作品 {book_id}", f"https://fixture-comic.example/cover/{book_id}.png"),
            "离线测试简介",
            ("测试作者",),
            ("标签",),
        )

    def chapters(self, book_id: str, page: int, _cancel):
        from cozone.core.comic_models import Chapter, ChapterPage

        specs = self._books.get(book_id, self._books["book-1"])
        chs = [Chapter(cid, title, num, external_url=ext) for cid, title, num, ext, _n in specs]
        return ChapterPage(chs, page, False, len(chs))

    def pages(self, chapter_id: str, _cancel):
        from cozone.core.comic_models import PageRef

        self.pages_calls.append(chapter_id)
        for specs in self._books.values():
            for cid, _t, _num, _ext, count in specs:
                if cid == chapter_id:
                    return [PageRef(cid, idx, f"https://fixture-comic.example/{cid}/{idx}.png") for idx in range(count)]
        return [PageRef(chapter_id, 0, f"https://fixture-comic.example/{chapter_id}/0.png")]

    def read(self, _page, _cancel) -> bytes:
        return self._png

    def cover(self, _url: str, _cancel) -> bytes:
        return self._png

    def close(self) -> None:
        pass


def test_comic_section_o1_cover_index_and_deleted_item_guard(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_cover_ready updates items in O(1) via _cover_items (0 grid row scans) and guards deleted items."""
    from cozone.core.comic_store import ComicStore
    from cozone.gui.studio import comic_section as cs

    src = _FakeComicSource(cover_count=80)
    host = SimpleNamespace(
        host=SimpleNamespace(
            sched=SimpleNamespace(try_add=lambda spec: spec),
            s=SimpleNamespace(out_dir=str(tmp_path / "out"), proxy_for=lambda _p: None),
        )
    )
    section = cs.ComicSection(host=host, store=ComicStore(tmp_path / "comic_db"), online=src, webtoon=src)
    try:
        section.resize(1000, 700)
        section.show()
        # Prevent background cover fetches so we control exact _cover_ready calls deterministically.
        monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)

        page = src.search("", 1, lambda: False)
        section._fill(page.items)
        qapp.processEvents()

        shared_key = ("webtoon", "https://fixture-comic.example/cover/shared.png")
        single_key = ("webtoon", "https://fixture-comic.example/cover/50.png")
        assert len(section._cover_items[shared_key]) == 2
        assert len(section._cover_items[single_key]) == 1

        # Pre-seed decoded QImage into PictureQueue.image() lookup.
        img = QImage(48, 64, QImage.Format_ARGB32)
        img.fill(QColor("#f59e0b"))
        monkeypatch.setattr(section.covers, "image", lambda k: img if k in (shared_key, single_key) else None)

        # Spy on grid.count() and grid.item() — O(1) _cover_ready must NOT scan grid rows!
        grid_scan_calls: list[str] = []
        monkeypatch.setattr(section.grid, "count", lambda: (grid_scan_calls.append("count"), 80)[1])
        monkeypatch.setattr(section.grid, "item", lambda n: (grid_scan_calls.append(f"item:{n}"), None)[1])

        before_icon_key = section._cover_items[shared_key][0].icon().cacheKey()
        section._cover_ready(shared_key)
        assert grid_scan_calls == [], f"_cover_ready scanned grid rows instead of O(1) lookup: {grid_scan_calls}"
        assert section._cover_items[shared_key][0].icon().cacheKey() != before_icon_key
        assert section._cover_items[shared_key][1].icon().cacheKey() != before_icon_key

        # Guard deleted items cleanly: mix a dead item (raises RuntimeError on setIcon) with a live item.
        class _DeadItem:
            def setIcon(self, _icon) -> None:  # noqa: N802
                raise RuntimeError("Internal C++ object (QListWidgetItem) already deleted.")

        live_item = section._cover_items[shared_key][0]
        section._cover_items[shared_key] = [_DeadItem(), live_item]
        section._cover_ready(shared_key)
        assert section._cover_items[shared_key] == [live_item]
        assert grid_scan_calls == []

        # Key whose entries are all deleted is pruned cleanly from _cover_items.
        section._cover_items[single_key] = [_DeadItem()]
        section._cover_ready(single_key)
        assert single_key not in section._cover_items
        assert grid_scan_calls == []
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


def test_comic_reader_last_3_pages_silent_preload_skips_external_and_stays_ram_only(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Advancing to current >= len(pages)-3 preloads next readable chapter into RAM only, consumed with 0 dup calls."""
    from cozone.core.comic_models import ComicItem
    from cozone.core.comic_store import ComicStore
    from cozone.gui.studio import comic_section as cs

    out_dir = tmp_path / "comic_out"
    db_dir = tmp_path / "comic_db"
    out_dir.mkdir(parents=True, exist_ok=True)
    src = _FakeComicSource(cover_count=4)
    host = SimpleNamespace(
        host=SimpleNamespace(
            sched=SimpleNamespace(try_add=lambda spec: spec),
            s=SimpleNamespace(out_dir=str(out_dir), proxy_for=lambda _p: None),
        )
    )
    section = cs.ComicSection(host=host, store=ComicStore(db_dir), online=src, webtoon=src)
    try:
        section.resize(1000, 700)
        section.show()
        monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)

        section.on_enter()
        assert _wait_until(qapp, lambda: section._worker is None, timeout_s=5.0)

        # Open book-1 -> opens ch-1 (6 pages) at page 0.
        book1 = ComicItem("webtoon", "book-1", "作品 book-1", "https://fixture-comic.example/cover/book-1.png")
        section._open_item(book1, read=True)
        assert _wait_until(
            qapp,
            lambda: section.stack.currentWidget() is section.reader and section._chapter is not None,
            timeout_s=5.0,
        )
        assert section._chapter.id == "ch-1"
        assert len(section.reader.canvas.pages) == 6
        assert src.pages_calls == ["ch-1"]
        assert section._preloaded_chapter is None

        # Pages 1 and 2 (< 6 - 3 = 3): must NOT trigger next-chapter preload yet.
        section.reader.canvas.goto(1)
        qapp.processEvents()
        section.reader.canvas.goto(2)
        QTest.qWait(60)
        assert src.pages_calls == ["ch-1"]
        assert section._preloaded_chapter is None

        # Snapshot disk files under out_dir and app_dir before preload.
        out_before = sorted(out_dir.rglob("*"))

        # Advance to page 3 (current == 3 >= len(pages) - 3): triggers silent background preload of ch-3!
        # Locked/external chapter ch-locked MUST be skipped!
        section.reader.canvas.goto(3)
        assert _wait_until(qapp, lambda: section._preloaded_chapter is not None, timeout_s=5.0)
        assert "ch-locked" not in src.pages_calls
        assert src.pages_calls == ["ch-1", "ch-3"]
        assert section._preloaded_chapter[:2] == ("webtoon", "ch-3")
        assert len(section._preloaded_chapter[2]) == 5
        assert sorted(out_dir.rglob("*")) == out_before

        # Advancing further to pages 4 & 5 does NOT duplicate preload calls.
        section.reader.canvas.goto(4)
        section.reader.canvas.goto(5)
        QTest.qWait(50)
        assert src.pages_calls == ["ch-1", "ch-3"]

        # Switching to next chapter consumes RAM preload cache with ZERO duplicate source.pages() calls!
        section.reader.chapter_requested.emit(1)
        assert _wait_until(
            qapp,
            lambda: section._chapter is not None and section._chapter.id == "ch-3",
            timeout_s=5.0,
        )
        assert src.pages_calls == ["ch-1", "ch-3"]
        assert section._preloaded_chapter is None
        assert len(section.reader.canvas.pages) == 5

        # Advance ch-3 to last 3 pages (page 2 of 5) -> preloads ch-4 into RAM.
        section.reader.canvas.goto(2)
        assert _wait_until(
            qapp,
            lambda: section._preloaded_chapter is not None and section._preloaded_chapter[1] == "ch-4",
            timeout_s=5.0,
        )

        # Leaving the reader clears RAM preload cache cleanly.
        section._close_reader()
        qapp.processEvents()
        assert section._preloaded_chapter is None
        assert section._preload_inflight is None
        assert section._preload_worker is None

        # Re-open ch-3, preload ch-4 again, then switch to book-2 -> old RAM preload cache cleared!
        section._open_chapter(section._chapters[2], start=0)
        assert _wait_until(
            qapp,
            lambda: section.stack.currentWidget() is section.reader and section._chapter.id == "ch-3",
            timeout_s=5.0,
        )
        section.reader.canvas.goto(2)
        assert _wait_until(qapp, lambda: section._preloaded_chapter is not None, timeout_s=5.0)

        book2 = ComicItem("webtoon", "book-2", "作品 book-2", "https://fixture-comic.example/cover/book-2.png")
        section._open_item(book2, read=True)
        assert section._preloaded_chapter is None
        assert _wait_until(
            qapp,
            lambda: section._chapter is not None and section._chapter.id == "b2-ch-1",
            timeout_s=5.0,
        )
        assert section._preloaded_chapter is None
        # Zero disk files written to out_dir by silent RAM preload.
        assert sorted(out_dir.rglob("*")) == out_before
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. _AlbumCoverCache Zero-Disk paint()


def test_music_album_cover_cache_zero_disk_paint_and_offthread_disk_prefetch(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_AlbumCoverCache.get() & paint() do 0 disk I/O and 0 sync scaling; prefetch loads disk cover off-thread."""
    from cozone.core import music_artwork
    from cozone.core.free_music_hub import FreeMusicHub, FreePlaylistCard
    from cozone.core.settings import Settings
    from cozone.gui.studio import page_music as pm

    url = "https://fixture-music.example/covers/album-01.png"
    png_bytes = _make_png_bytes(96, 96, "#8b5cf6")

    # Part A: Standalone _AlbumCoverCache.get() and _PlaylistCardDelegate.paint() with existing .img on disk.
    disk_dir = tmp_path / "music_covers_unit"
    disk_dir.mkdir(parents=True, exist_ok=True)
    cache = pm._AlbumCoverCache(disk_dir=disk_dir)
    dp = cache._disk_path(url)
    assert dp is not None
    dp.write_bytes(png_bytes)
    assert dp.is_file()

    model = pm._PlaylistGridModel()
    card = FreePlaylistCard(
        card_id="card-1",
        source="all",
        title="离线歌单封面测试",
        subtitle="测试副标题",
        category="hot",
        badge="精选",
        cover_url=url,
    )
    model.set_items([card])
    delegate = pm._PlaylistCardDelegate(cache)

    disk_ops: list[str] = []
    scale_ops: list[str] = []

    orig_exists = Path.exists
    orig_is_file = Path.is_file
    orig_read_bytes = Path.read_bytes
    orig_qimage_scaled = QImage.scaled
    orig_scale_helper = pm._scale_cover_image

    def _guard_exists(self_p: Path) -> bool:
        if self_p == dp or str(self_p).endswith(".img"):
            disk_ops.append(f"exists:{self_p.name}")
        return orig_exists(self_p)

    def _guard_is_file(self_p: Path) -> bool:
        if self_p == dp or str(self_p).endswith(".img"):
            disk_ops.append(f"is_file:{self_p.name}")
        return orig_is_file(self_p)

    def _guard_read_bytes(self_p: Path) -> bytes:
        if self_p == dp or str(self_p).endswith(".img"):
            disk_ops.append(f"read_bytes:{self_p.name}")
        return orig_read_bytes(self_p)

    def _guard_qimage_scaled(self_img: QImage, *args, **kwargs) -> QImage:
        scale_ops.append("QImage.scaled")
        return orig_qimage_scaled(self_img, *args, **kwargs)

    def _guard_scale_helper(img: QImage, *, dpr: float = 1.0) -> QImage:
        scale_ops.append("_scale_cover_image")
        return orig_scale_helper(img, dpr=dpr)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "exists", _guard_exists)
        mp.setattr(Path, "is_file", _guard_is_file)
        mp.setattr(Path, "read_bytes", _guard_read_bytes)
        mp.setattr(QImage, "scaled", _guard_qimage_scaled)
        mp.setattr(pm, "_scale_cover_image", _guard_scale_helper)

        # 1. Direct _AlbumCoverCache.get(url) must return None with ZERO disk I/O and ZERO scaling.
        assert cache.get(url, dpr=1.0) is None
        assert disk_ops == []
        assert scale_ops == []

        # 2. _PlaylistCardDelegate.paint() must perform ZERO disk I/O and ZERO synchronous QImage.scaled.
        canvas = QImage(220, 290, QImage.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.transparent)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 184, 260)
        opt.state = QStyle.State_Enabled
        opt.font = qapp.font()
        painter = QPainter(canvas)
        try:
            delegate.paint(painter, opt, model.index(0, 0))
        finally:
            painter.end()

        assert disk_ops == [], f"paint() touched disk unexpectedly: {disk_ops}"
        assert scale_ops == [], f"paint() performed synchronous QImage.scaled: {scale_ops}"

    # Part B: MusicHubPage._prefetch_covers() loads the existing .img off-thread with 0 HTTP requests
    # and populates _mem on the GUI thread.
    from cozone.gui.studio.page_cnhifi import CnHifiStandalonePage

    monkeypatch.setattr(FreeMusicHub, "featured_cards", lambda _self, _cat="all": [])
    monkeypatch.setattr(CnHifiStandalonePage, "_hydrate_covers_async", lambda _self, *_a, **_kw: None)
    http_calls: list[str] = []

    def _forbid_http(req_url: str, **_kw) -> bytes:
        http_calls.append(req_url)
        raise AssertionError(f"Unexpected HTTP fetch when disk cover already exists: {req_url}")

    monkeypatch.setattr(music_artwork, "fetch_cover_bytes", _forbid_http)
    monkeypatch.setattr(music_artwork, "resolve_track_cover_url", lambda *_a, **_kw: "")

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "downloads")))
    page = pm.MusicHubPage(host)
    try:
        # Place valid .img directly in page._cover_cache's disk directory.
        page_dp = page._cover_cache._disk_path(url)
        assert page_dp is not None
        page_dp.parent.mkdir(parents=True, exist_ok=True)
        page_dp.write_bytes(png_bytes)
        assert page._cover_cache.get(url) is None

        disk_load_threads: list[bool] = []
        put_image_threads: list[bool] = []
        orig_load_disk = page._cover_cache.load_disk_image
        orig_put_image = page._cover_cache.put_image

        def _spy_load_disk(u: str, *, dpr: float = 1.0):
            disk_load_threads.append(threading.current_thread() is threading.main_thread())
            return orig_load_disk(u, dpr=dpr)

        def _spy_put_image(u: str, img, *, dpr: float = 1.0, raw_bytes=None):
            put_image_threads.append(threading.current_thread() is threading.main_thread())
            return orig_put_image(u, img, dpr=dpr, raw_bytes=raw_bytes)

        monkeypatch.setattr(page._cover_cache, "load_disk_image", _spy_load_disk)
        monkeypatch.setattr(page._cover_cache, "put_image", _spy_put_image)

        page._prefetch_covers([url])
        assert _wait_until(qapp, lambda: page._cover_cache.get(url) is not None, timeout_s=5.0)

        assert http_calls == [], f"Disk-cached cover must make 0 HTTP requests, got {http_calls}"
        assert disk_load_threads == [False], "load_disk_image must run on a background worker thread"
        assert put_image_threads == [True], "put_image must populate _mem on the GUI main thread"
        pix = page._cover_cache.get(url)
        assert pix is not None and not pix.isNull()
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Resource & DB non-blocking hygiene


def test_cinema_hub_page_shutdown_closes_and_clears_all_poster_sessions(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CinemaHubPage.shutdown() closes every requests.Session in _poster_sessions and clears the dict."""
    from cozone.gui.studio.page_cinema import CinemaHubPage

    page = CinemaHubPage(None)
    page._init_load_timer.stop()
    try:
        s_direct = page._get_poster_session(None)
        s_proxy = page._get_poster_session("http://127.0.0.1:7890")
        assert s_direct is not s_proxy
        assert len(page._poster_sessions) == 2

        closed: list[str] = []

        def _wrap_close(label: str, sess) -> None:
            orig_close = sess.close

            def _tracked_close() -> None:
                closed.append(label)
                orig_close()

            monkeypatch.setattr(sess, "close", _tracked_close)

        _wrap_close("direct", s_direct)
        _wrap_close("proxy", s_proxy)

        page.shutdown()
        assert page._poster_sessions == {}
        assert sorted(closed) == ["direct", "proxy"]
    finally:
        if not getattr(page, "_shut", False):
            page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


def test_resume_memory_set_persistent_false_deletes_rows_without_vacuum(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ResumeMemory.set_persistent(False) synchronously deletes watch_history rows with 0 VACUUM statements."""
    from cozone.gui.studio import player_tools as pt

    base = tmp_path / "resume_db"
    settings_path = tmp_path / "ui_state.ini"
    settings_factory = lambda: QSettings(str(settings_path), QSettings.IniFormat)  # noqa: E731

    marks = pt.BookmarkList()
    mem = pt.ResumeMemory(marks, base_dir=base, settings_factory=settings_factory)
    try:
        assert mem.set_persistent(True) == pt.PersistResult(enabled=True, ok=True)
        mem.put("DEMO-001", 60_000, 600_000)
        mem.put("DEMO-002", 95_000, 600_000)
        marks.add("DEMO-001", 12_000)

        db_path = mem._store.db_path
        with sqlite3.connect(str(db_path)) as check_conn:
            before_count = check_conn.execute(
                "SELECT COUNT(*) FROM watch_history WHERE source_id = ?",
                (pt._SOURCE_ID,),
            ).fetchone()[0]
        assert before_count == 2

        executed_sql: list[str] = []
        orig_connect = sqlite3.connect

        class _RecordingConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def execute(self, sql: str, *args, **kwargs):
                executed_sql.append(str(sql))
                return self._inner.execute(sql, *args, **kwargs)

            def executescript(self, sql_script: str):
                executed_sql.append(str(sql_script))
                return self._inner.executescript(sql_script)

            def commit(self) -> None:
                self._inner.commit()

            def close(self) -> None:
                self._inner.close()

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: _RecordingConn(orig_connect(*a, **kw)))

        res = mem.set_persistent(False)
        assert res == pt.PersistResult(enabled=False, ok=True, deleted_positions=2, deleted_bookmarks=True)
        assert mem.persistent is False
        assert not (base / pt.BOOKMARK_FILE).exists()

        # Verify synchronously: watch_history rows for _SOURCE_ID are completely deleted.
        with orig_connect(str(db_path)) as verify_conn:
            after_count = verify_conn.execute(
                "SELECT COUNT(*) FROM watch_history WHERE source_id = ?",
                (pt._SOURCE_ID,),
            ).fetchone()[0]
        assert after_count == 0

        # Critical non-blocking contract: ZERO VACUUM statements executed!
        assert executed_sql, "Expected SQL statements during ResumeMemory._disable()"
        assert any("DELETE FROM watch_history" in sql for sql in executed_sql)
        assert not any("VACUUM" in sql.upper() for sql in executed_sql), (
            f"Blocking VACUUM must not run on GUI thread: {executed_sql}"
        )
    finally:
        marks.shutdown()
        mem.shutdown()

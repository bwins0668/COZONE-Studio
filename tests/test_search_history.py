"""Comprehensive offline unit & offscreen GUI tests for COZONE unified Search History."""
from __future__ import annotations

import json
import os
from pathlib import Path
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QGraphicsDropShadowEffect, QPushButton, QWidget

from cozone.core import config_backup, settings as settings_mod
from cozone.core.cinema_store import CinemaStore
from cozone.core.netdisk_search_store import NetdiskSourceStore
from cozone.core.search_history_store import (
    EphemeralSearchHistory,
    SearchHistoryStore,
    clear_all_workspace_search_history,
    sanitize_search_query,
    shared_search_history_store,
    should_record_query,
)
from cozone.gui.studio import (
    accounts_overlay,
    page_control_center,
    window as studio_win_mod,
)
from cozone.gui.studio.search_history_bar import SearchHistoryBar
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers

qt_helpers.silence_message_boxes(page_control_center, accounts_overlay, studio_win_mod)


def _mk_url(scheme: str, host: str, path: str = "") -> str:
    """Build test URL dynamically without raw scheme literals."""
    return f"{scheme}://{host}{path}"


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _isolated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)
    app_root = appdata / "COZONE"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    return app_root


# ------------------------------------------------------------------ 1. Core store tests


def test_sanitize_and_should_record_query_rejects_urls_paths_and_secrets() -> None:
    assert sanitize_search_query("  周杰伦   晴天  ") == "周杰伦 晴天"
    assert should_record_query("三体") is True
    assert should_record_query("FLAC 24bit 经典发烧") is True

    assert should_record_query("") is False
    assert should_record_query("   ") is False
    assert should_record_query(_mk_url("https", "example.test", "/video/1")) is False
    assert should_record_query(_mk_url("http", "127.0.0.1:8080", "/stream.m3u8")) is False
    assert should_record_query("magnet:?xt=urn:btih:0123456789abcdef") is False
    assert should_record_query("ed2k" + "://|file|demo.mkv|1234|hash|/") is False
    assert should_record_query("C:\\Users\\demo\\video.mp4") is False
    assert should_record_query("\\\\nas\\media\\movie.mkv") is False
    assert should_record_query("query token=secret123") is False
    assert should_record_query("my password=abc") is False
    assert should_record_query("foo sessdata=xyz") is False


def test_search_history_store_mru_dedup_cap_prefix_remove_clear_and_reload(tmp_path: Path) -> None:
    store = SearchHistoryStore(base_dir=tmp_path, max_items=4)
    assert store.list_recent("music") == []
    assert store.total_count() == 0

    store.record("music", "周杰伦")
    store.record("music", "Bach Cello")
    store.record("music", "久石让")
    store.record("music", "bach cello")  # case-insensitive dedup + casing update + MRU promote
    assert store.list_recent("music") == ["bach cello", "久石让", "周杰伦"]

    # Ignored URL does not alter list
    store.record("music", _mk_url("https", "y.qq.com", "/playlist/123"))
    assert store.list_recent("music") == ["bach cello", "久石让", "周杰伦"]

    # Enforce max_items cap
    store.record("music", "Hans Zimmer")
    store.record("music", "坂本龙一")
    assert store.list_recent("music") == ["坂本龙一", "Hans Zimmer", "bach cello", "久石让"]

    # Prefix filter ranks prefix matches ahead of mid-string matches
    store.record("cinema", "沙丘2")
    store.record("cinema", "星际沙丘")
    assert store.list_recent("cinema", prefix="沙丘") == ["沙丘2", "星际沙丘"]

    # Global recent aggregation across public scopes
    global_recent = store.list_global_recent(limit=6)
    assert global_recent[0] == ("cinema", "星际沙丘")
    assert ("music", "坂本龙一") in global_recent

    # Persistence across fresh store instance
    reloaded = SearchHistoryStore(base_dir=tmp_path, max_items=4)
    assert reloaded.list_recent("music") == ["坂本龙一", "Hans Zimmer", "bach cello", "久石让"]

    # Single-item remove (case-insensitive)
    assert reloaded.remove("music", "HANS ZIMMER") == ["坂本龙一", "bach cello", "久石让"]
    assert reloaded.total_count() == 5

    # Per-scope clear leaves other scopes intact
    assert reloaded.clear("cinema") == 2
    assert reloaded.list_recent("cinema") == []
    assert reloaded.list_recent("music") == ["坂本龙一", "bach cello", "久石让"]

    # Clear all scopes
    assert reloaded.clear() == 3
    assert reloaded.total_count() == 0


def test_ephemeral_search_history_is_strictly_ram_only(tmp_path: Path) -> None:
    before = set(tmp_path.rglob("*"))
    hist = EphemeralSearchHistory(max_items=3)
    hist.record("Alpha")
    hist.record("Beta")
    hist.record("alpha")
    hist.record("Gamma")
    hist.record("Delta")
    assert hist.list_recent() == ["Delta", "Gamma", "alpha"]
    assert hist.list_recent(prefix="al") == ["alpha"]
    assert hist.remove("GAMMA") == ["Delta", "alpha"]
    assert hist.clear() == 2
    assert hist.count() == 0
    assert set(tmp_path.rglob("*")) == before


def test_cinema_store_delete_recent_search_and_clear_all_workspace_history(tmp_path: Path) -> None:
    cstore = CinemaStore(base_dir=tmp_path)
    try:
        cstore.record_search("流浪地球")
        cstore.record_search("三体")
        cstore.record_search(_mk_url("https", "vod.example.test", "/live.m3u8"))
        assert cstore.list_recent_searches() == ["三体", "流浪地球"]
        cstore.delete_recent_search("三体")
        assert cstore.list_recent_searches() == ["流浪地球"]
    finally:
        cstore.close()

    nstore = NetdiskSourceStore(base_dir=tmp_path)
    nstore.record_history("4K 原盘")
    nstore.record_history("无损合集")
    assert list(nstore.load_history()) == ["无损合集", "4K 原盘"]

    sstore = SearchHistoryStore(base_dir=tmp_path)
    sstore.record("music", "陈奕迅")
    sstore.record("live", "CCTV5")

    cleared = clear_all_workspace_search_history(base_dir=tmp_path)
    assert cleared == 5

    assert SearchHistoryStore(base_dir=tmp_path).total_count() == 0
    cstore2 = CinemaStore(base_dir=tmp_path)
    try:
        assert cstore2.list_recent_searches() == []
    finally:
        cstore2.close()
    assert nstore.load_history() == ()


def test_config_backup_excludes_search_history_json(tmp_path: Path) -> None:
    src_dir = tmp_path / "profile"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "settings.json").write_text(json.dumps({"theme": "obsidian"}), encoding="utf-8")
    SearchHistoryStore(base_dir=src_dir).record("music", "PRIVATE_SEARCH_TERM_999")
    assert (src_dir / "search_history.json").is_file()

    cap_zip = tmp_path / "capsule.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    with zipfile.ZipFile(cap_zip, "r") as zf:
        names = set(zf.namelist())
        assert "search_history.json" not in names
        for name in names:
            assert "PRIVATE_SEARCH_TERM_999" not in zf.read(name).decode("utf-8", errors="ignore")


# ------------------------------------------------------------------ 2. Shared UI widget tests


def test_search_history_bar_interaction_theme_and_tooltip_guard(qapp: QApplication) -> None:
    host = QWidget()
    bar = SearchHistoryBar(host, max_visible=5)
    selected: list[str] = []
    removed: list[str] = []
    cleared: list[int] = []
    items = ["三体", "沙丘", "流浪地球"]

    bar.bind_callbacks(
        load_fn=lambda: list(items),
        on_select=lambda q: selected.append(q),
        remove_fn=lambda q: (removed.append(q), items.remove(q), bar.refresh()),
        clear_fn=lambda: (cleared.append(1), items.clear(), bar.refresh()),
    )
    host.show()
    _flush(qapp)

    assert bar.isVisible()
    assert bar.chip_queries() == ["三体", "沙丘", "流浪地球"]
    assert bar.graphicsEffect() is None
    assert not bar.findChildren(QGraphicsDropShadowEffect)

    # All button tooltips must respect <= 18 chars copy-guard
    for btn in bar.findChildren(QPushButton):
        assert len(btn.toolTip()) <= 18

    # Click chip text button
    pick_btns = [b for b in bar.findChildren(QPushButton, "studioSearchHistoryPickBtn")]
    assert len(pick_btns) == 3
    pick_btns[1].click()
    assert selected == ["沙丘"]

    # Click inline × delete button on first chip
    del_btns = [b for b in bar.findChildren(QPushButton, "studioSearchHistoryDelBtn")]
    del_btns[0].click()
    _flush(qapp)
    assert removed == ["三体"]
    assert bar.chip_queries() == ["沙丘", "流浪地球"]

    # Switch themes cleanly without crash
    for preset in ("alabaster", "paper", "obsidian"):
        studio_theme.apply(preset, app=qapp)
        _flush(qapp)
    assert bar.chip_queries() == ["沙丘", "流浪地球"]

    # Click clear-all button -> hides automatically when empty
    clr_btn = bar.findChild(QPushButton, "studioSearchHistoryClearBtn")
    assert clr_btn is not None
    clr_btn.click()
    _flush(qapp)
    assert cleared == [1]
    assert bar.chip_queries() == []
    assert not bar.isVisible()

    host.close()
    host.deleteLater()
    _flush(qapp)


# ------------------------------------------------------------------ 3. Workspace GUI integration tests


def test_music_and_cnhifi_search_history_integration(qapp: QApplication, tmp_path: Path, monkeypatch) -> None:
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost
    from cozone.gui.studio.page_music import MusicHubPage

    opts = Settings(out_dir=str(tmp_path / "dl"))
    host = StudioHost(opts)
    page = MusicHubPage(host)
    monkeypatch.setattr(page, "_start_search", lambda _kw: None)
    try:
        # Aggregate music search records keywords and skips URLs
        page.set_source("aggregate")
        page.search_input.setText("周杰伦")
        page._on_search_clicked()
        page.search_input.setText(_mk_url("https", "y.qq.com", "/n/ryqq/playlist/123"))
        page._on_search_clicked()
        assert shared_search_history_store().list_recent("music") == ["周杰伦"]

        # CNHiFi search records keywords and skips CNHiFi URLs
        page.set_source("cnhifi")
        page.search_input.setText("贝多芬交响曲")
        page._on_search_clicked()
        page.search_input.setText(_mk_url("https", "www.cnhifi.com", "/show/?id=42"))
        page._on_search_clicked()
        assert shared_search_history_store().list_recent("cnhifi") == ["贝多芬交响曲"]

        shared_search_history_store().clear("music")
        shared_search_history_store().clear("cnhifi")
        assert shared_search_history_store().list_recent("music") == []
        assert shared_search_history_store().list_recent("cnhifi") == []
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)


def test_cinema_and_live_search_history_integration(qapp: QApplication, tmp_path: Path, monkeypatch) -> None:
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost
    from cozone.gui.studio.page_cinema import CinemaHubPage
    from cozone.gui.studio.page_live import LiveHubPage

    opts = Settings(out_dir=str(tmp_path / "dl"))
    host = StudioHost(opts)
    cinema = CinemaHubPage(host)
    cinema._init_load_timer.stop()
    monkeypatch.setattr("cozone.gui.studio.page_cinema.search_cinema_sources", lambda *a, **k: ([], {}, 0))
    live = LiveHubPage(host, auto_probe=False)
    monkeypatch.setattr(live, "_start_source_load", lambda *_a, **_k: None)
    try:
        # Cinema records in CinemaStore and mirrors to shared store
        cinema.search_edit.setText("葬送的芙莉莲")
        cinema._on_search_submitted()
        cinema.search_edit.setText("奥本海默")
        cinema._on_search_submitted()
        assert cinema._search_chips_bar.chip_queries()[:2] == ["奥本海默", "葬送的芙莉莲"]
        assert "奥本海默" in shared_search_history_store().list_recent("cinema")

        # Single-item delete removes from both CinemaStore & shared store
        cinema.delete_search_history_item("奥本海默")
        assert cinema._search_chips_bar.chip_queries() == ["葬送的芙莉莲"]
        assert "奥本海默" not in shared_search_history_store().list_recent("cinema")

        # Live records on editingFinished (>= 2 chars) and ignores 1-char typing
        live.search_edit.setText("C")
        live.search_edit.editingFinished.emit()
        assert live.search_history_bar.chip_queries() == []

        live.search_edit.setText("CCTV")
        live.search_edit.editingFinished.emit()
        assert live.search_history_bar.chip_queries() == ["CCTV"]

        # Selecting chip restores text into search_edit
        live.search_edit.clear()
        live.search_history_bar.query_selected.emit("CCTV")
        assert live.search_edit.text() == "CCTV"
    finally:
        cinema.shutdown()
        cinema.close()
        cinema.deleteLater()
        live.shutdown()
        live.close()
        live.deleteLater()
        host.shutdown()
        _flush(qapp)


def test_discover_netdisk_library_omnibar_palette_and_control_center(
    qapp: QApplication, tmp_path: Path, monkeypatch
) -> None:
    from cozone.core.settings import Settings
    from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **k: [])
    opts = Settings(out_dir=str(tmp_path / "dl"))
    opts.check_updates = opts.health_probe = False
    win = StudioWindow(opts)
    win.page_cinema._init_load_timer.stop()
    win.show()
    _flush(qapp)
    try:
        # 1. DiscoverHubPage records keyword searches
        win.switch_page("discover")
        _flush(qapp)
        monkeypatch.setattr(win.page_discover, "_init_subview", lambda *a, **k: None)
        win.page_discover.search_keyword("开源纪录片", tab="magnet")
        assert "开源纪录片" in win.page_discover.search_history_bar.chip_queries()

        # 2. NetdiskSearchWidget single-item × delete & clear
        nw = NetdiskSearchWidget()
        try:
            nw._store.record_history("4K 蓝光")
            nw._store.record_history("Python 电子书")
            nw._refresh_history_chips()
            nw._remove_search_history_item("Python 电子书")
            assert list(nw._store.load_history()) == ["4K 蓝光"]
            nw._clear_search_history()
            assert nw._store.load_history() == ()
        finally:
            nw.close()
            nw.deleteLater()

        # 3. LibraryPage records on Enter (>= 2 chars) without single-char spam
        win.switch_page("library")
        _flush(qapp)
        win.page_library.search_edit.setText("a")
        win.page_library.search_edit.editingFinished.emit()
        assert win.page_library.search_history_bar.chip_queries() == []
        win.page_library.search_edit.setText("演唱会")
        win.page_library.search_edit.returnPressed.emit()
        assert win.page_library.search_history_bar.chip_queries() == ["演唱会"]

        # 4. OmniBar + IntentPopover Key_Down recall on empty input
        shared_search_history_store().record("omnibar", "太空漫游")
        win.omnibar.set_workspace_mode("grab")
        win.omnibar.input.clear()
        down_ev = QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier)
        assert win.omnibar.eventFilter(win.omnibar.input, down_ev) is True
        assert win.popover.isVisible()
        assert "太空漫游" in win.popover.history_bar.chip_queries()
        win.popover.dismiss()

        # 5. Ctrl+K Command Palette semantic recent-search recall & empty-query top invariance
        pal = win.cmd_palette
        pal._rebuild("")
        assert pal._entries[0][0] == "影院"
        assert pal._entries[1][0] == "直播"
        pal._rebuild("太空")
        assert any(lbl == "最近搜索 · 太空漫游" for lbl, _h, _fn in pal._entries)

        # 6. ControlCenterPage one-click clear_search_history wipes all stores & refreshes bars
        win.switch_page("control")
        _flush(qapp)
        cleared = win.page_control.clear_search_history()
        assert cleared >= 2
        assert shared_search_history_store().total_count() == 0
        assert win.page_discover.search_history_bar.chip_queries() == []
        assert win.page_library.search_history_bar.chip_queries() == []
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(qapp)


def test_comic_isolated_history_and_portal_ram_only_privacy(
    qapp: QApplication, tmp_path: Path, monkeypatch
) -> None:
    from cozone.gui.studio.comic_section import ComicSection
    from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage
    from cozone.gui.studio.vhub_section import VhubSection

    # 1. ComicSection persists isolated inside ComicStore, never in search_history.json
    comic = ComicSection()
    monkeypatch.setattr(comic, "_load_page", lambda _p: None)
    try:
        comic.where.set_current("online", emit=False)
        comic.search.setText("葬送的芙莉莲")
        comic._search(1)
        assert comic.search_history_bar.chip_queries() == ["葬送的芙莉莲"]
        assert not (settings_mod.app_dir() / "search_history.json").exists()
        comic._remove_search_history("葬送的芙莉莲")
        assert comic.search_history_bar.chip_queries() == []
    finally:
        comic.shutdown()
        comic.close()
        comic.deleteLater()

    # 2. VhubSection is strictly RAM-only and wipes on shutdown()
    vhub = VhubSection()
    monkeypatch.setattr(vhub, "_load_catalog", lambda *_a, **_k: None)
    try:
        vhub.search_edit.setText("PRIVATE_VHUB_QUERY")
        vhub._on_search()
        assert vhub.search_history_bar.chip_queries() == ["PRIVATE_VHUB_QUERY"]
        assert not (settings_mod.app_dir() / "search_history.json").exists()
        assert shared_search_history_store().total_count() == 0
    finally:
        vhub.shutdown()
        assert vhub._search_history.count() == 0
        vhub.close()
        vhub.deleteLater()

    # 3. JavdbCinemaStage is strictly RAM-only and wipes on shutdown()
    jstage = JavdbCinemaStage()
    monkeypatch.setattr(jstage, "_emit_search_or_load", lambda *_a, **_k: None, raising=False)
    try:
        jstage.search_input.setText("PRIVATE_JAVDB_QUERY")
        jstage._on_search_triggered()
        assert jstage.search_history_bar.chip_queries() == ["PRIVATE_JAVDB_QUERY"]
        assert not (settings_mod.app_dir() / "search_history.json").exists()
        assert shared_search_history_store().total_count() == 0
    finally:
        jstage.shutdown()
        assert jstage._search_history.count() == 0
        jstage.close()
        jstage.deleteLater()
    _flush(qapp)

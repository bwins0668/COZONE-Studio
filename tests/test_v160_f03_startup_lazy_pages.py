"""v1.6.0 WS-D3 (F03) regression & contract verification suite:
1. StudioWindow.__init__ never triggers CinemaHubPage.__getattr__ / CinemaPlayerWindow / CinemaPlayerWidget;
   watch_view_built signal lazily binds player signals; top-level cinema_player imports sunk;
   duplicate startup refresh_fn() & _refresh_nav_icons() coalesced; _CinemaHeroBanner._auto_timer pauses on hide/minimize.
2. BrowserBridgeServer skips blocking Windows socket.getfqdn() reverse-DNS lookup in _BridgeHTTPServer.server_bind().
3. LiveHubPage spawns 0 idle Qt.Tool windows, defers LiveHealthStore disk load & avoids duplicate
   _sync_dpi_control_heights(), debounces search_edit textChanged (75ms single-shot, Enter/_apply_filters immediate),
   and binds studio_theme.theme_changed to re-tint icons cleanly.
4. LibraryPage spawns 0 idle LightboxOverlay/_LightboxHudBar, moves all 6 startup SQLite queries out of __init__
   into first showEvent/refresh_async(), routes filter combos via _on_debounced_filter, rebinds _hooked_mp on
   playback_generation_changed, and offloads 3s position writes to a single-thread coalescing background flusher.
5. EbookHubPage lazily constructs reflow_view/pdf_view/sources_sec/shelf_sec on first switch_section/access and
   eliminates repeated findChildren(QSlider) scans while preserving click-to-jump sliders.
6. Static hygiene across all F03-owned files (UTF-8 LF, 0 #RRGGBB hex in studio files, tooltips <= 20 chars).
"""
from __future__ import annotations

import ast
import http.client
import json
import os
from pathlib import Path
import re
import socket
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow, QSlider, QWidget

from cozone.core import browser_bridge as browser_bridge_mod
from cozone.core import settings as _settings
from cozone.core.cinema_models import CinemaItem
from cozone.core.ebook_hub import EbookHubService
from cozone.core.ebook_store import EbookStore
from cozone.core.library import Library
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import LiveEpgService
from cozone.core.live_health import LiveHealthStore
from cozone.core.settings import Settings
from cozone.gui.studio import cinema_poster_wall as poster_wall_mod
from cozone.gui.studio import page_cinema as page_cinema_mod
from cozone.gui.studio import page_ebook as page_ebook_mod
from cozone.gui.studio import page_library as page_library_mod
from cozone.gui.studio import page_live as page_live_mod
from cozone.gui.studio import window as window_mod
from cozone.gui.studio.cinema_poster_wall import _CinemaHeroBanner, _PosterCache
from cozone.gui.studio.ebook_widgets import AsyncCoverPool
from cozone.gui.studio.library_lightbox import LightboxOverlay, _LightboxHudBar
from cozone.gui.studio.page_cinema import CinemaHubPage
from cozone.gui.studio.page_ebook import EbookHubPage
from cozone.gui.studio.page_library import LibraryPage, LibraryPlaybackStore
from cozone.gui.studio.page_live import LiveHubPage
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, ticks: int = 5) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _wait_until(app: QApplication, predicate, timeout_ms: int = 4000) -> None:
    elapsed = 0
    while not predicate() and elapsed < timeout_ms:
        QTest.qWait(15)
        app.processEvents()
        elapsed += 15
    assert predicate(), f"Condition did not become True within {timeout_ms}ms"


class _SignalStub:
    def __init__(self) -> None:
        self._slots: list = []

    def connect(self, slot) -> None:
        if slot not in self._slots:
            self._slots.append(slot)

    def disconnect(self, slot=None) -> None:
        if slot is None:
            self._slots.clear()
        elif slot in self._slots:
            self._slots.remove(slot)

    def emit(self, *args) -> None:
        for slot in list(self._slots):
            slot(*args)


class _FakeLibraryHost(QObject):
    library_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, lib: Library | None, out_dir: Path) -> None:
        super().__init__()
        self.library = lib
        self._lib_problem = ""
        self.s = SimpleNamespace(out_dir=str(out_dir), bt_skip_dirs=lambda: ())
        self.sched = None
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)


class _FakeLiveHost:
    def __init__(self, out_dir: str = "") -> None:
        self.s = SimpleNamespace(proxy_for=lambda _name: "", out_dir=out_dir)

    def analyse_text(self, text: str) -> dict:
        return {"count": 0, "text": text}


def _make_live_channel(key: str, name: str, *, country: str = "中国大陆", category: str = "新闻资讯") -> LiveChannel:
    return LiveChannel(
        key=key,
        name=name,
        provider="公开源",
        country=country,
        language="中文",
        category=category,
        url=f"https://93.184.216.34/{key}.m3u8",
        source_type="hls",
    )


def _icon_signature(icon, size: int = 16) -> bytes:
    img = icon.pixmap(size, size).toImage()
    return bytes(img.constBits())


# ======================================================================
# 1. StudioWindow Startup: Zero Eager CinemaPlayer + Coalesced Startup
# ======================================================================


def test_studio_window_startup_never_builds_cinema_watch_and_coalesces_nav_refresh(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    monkeypatch.setattr(window_mod.StudioWindow, "_setup_tray", lambda _self: None)
    monkeypatch.setattr(window_mod.StudioWindow, "_setup_net_recovery", lambda _self: None)

    player_win_calls: list[int] = []
    nav_refresh_calls: list[int] = []
    sync_resume_calls: list[int] = []

    orig_refresh_nav = window_mod.StudioWindow._refresh_nav_icons

    def _spy_refresh_nav(self) -> None:
        nav_refresh_calls.append(1)
        orig_refresh_nav(self)

    monkeypatch.setattr(window_mod.StudioWindow, "_refresh_nav_icons", _spy_refresh_nav)

    orig_wire_resume = window_mod.StudioWindow._wire_omnibar_resume_signals

    def _spy_wire_resume(self) -> None:
        bar = getattr(self, "omnibar", None)
        if bar is not None and hasattr(bar, "refresh_resume_suggestions"):
            orig_fn = bar.refresh_resume_suggestions

            def _wrapped(*args, **kwargs):
                sync_resume_calls.append(1)
                return orig_fn(*args, **kwargs)

            bar.refresh_resume_suggestions = _wrapped  # type: ignore[method-assign]
        orig_wire_resume(self)

    monkeypatch.setattr(window_mod.StudioWindow, "_wire_omnibar_resume_signals", _spy_wire_resume)

    class _FakeLazyPlayer(QWidget):
        progress_snapshot = Signal(object, str, int, str, str, int, int)
        episode_finished = Signal()
        prewarm_next_requested = Signal()
        prev_episode_requested = Signal()
        next_episode_requested = Signal()
        playback_failed = Signal(str)
        fullscreen_toggled = Signal(bool)
        fullscreen_drawer_requested = Signal()
        widescreen_toggled = Signal(bool)
        prefs_changed = Signal(dict)
        auto_next_changed = Signal(bool)
        download_episode_requested = Signal(str, str)
        retry_other_source_requested = Signal()
        search_alt_keyword_requested = Signal()
        search_4k_requested = Signal()
        back_to_discover_requested = Signal()
        pip_requested = Signal()
        status_message = Signal(str)
        playback_started = Signal()
        playback_generation_changed = Signal(int)

        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self.is_fullscreen = False
            self._auto_next = True

        def set_hidden_actions(self, _actions) -> None:
            pass

        def set_prefs_dir(self, _path) -> None:
            pass

        def play_episode(self, *_args, **_kwargs) -> bool:
            return True

        def is_playing(self) -> bool:
            return False

        def stop_playback(self) -> None:
            pass

        def release_idle_memory(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

    class _FakeLazyPlayerWindow(QWidget):
        closed_by_user = Signal()
        back_requested = Signal()
        drawer_toggle_requested = Signal()
        drawer_close_requested = Signal()

        def __init__(self, _host, parent_window=None, base_dir=None) -> None:
            super().__init__(None)
            player_win_calls.append(1)
            from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout
            from cozone.gui.studio.widgets import StudioCard

            self._watch_lay = QHBoxLayout(self)
            self._watch_hdr = QWidget(self)
            hdr_l = QHBoxLayout(self._watch_hdr)
            self.watch_title_lbl = QLabel("", self._watch_hdr)
            self.drawer_toggle_btn = QPushButton("选集", self._watch_hdr)
            self.search_4k_btn = QPushButton("搜4K", self._watch_hdr)
            self.watchlist_btn = QPushButton("追剧", self._watch_hdr)
            for w in (self.watch_title_lbl, self.drawer_toggle_btn, self.search_4k_btn, self.watchlist_btn):
                hdr_l.addWidget(w)
            self.player = _FakeLazyPlayer(self)
            self._watch_side = StudioCard(self)
            self._fs_drawer = self._watch_side
            self._shut = False
            self.is_standalone = True

        def set_media_key_handler(self, _fn) -> None:
            pass

        def present(self, *, activate: bool = False) -> None:
            pass

        def hide_for_navigation(self) -> None:
            self.hide()

        def set_drawer_open(self, _open: bool) -> None:
            pass

        def set_fullscreen(self, _fs: bool) -> None:
            pass

        def shutdown(self) -> None:
            self._shut = True

    monkeypatch.setattr(page_cinema_mod, "CinemaPlayerWindow", _FakeLazyPlayerWindow)

    s = Settings()
    s.out_dir = str(tmp_path / "dl")
    s.check_updates = False
    win = window_mod.StudioWindow(s, start_in_tray=False, resume_restored=False)
    try:
        # 1) Zero eager CinemaPlayerWindow creation & zero __getattr__ watch trap during __init__
        assert win.page_cinema is not None
        assert win.page_cinema._watch_built is False
        assert "_player_win" not in win.page_cinema.__dict__
        assert "player" not in win.page_cinema.__dict__
        assert player_win_calls == []

        # 2) Coalesced startup _refresh_nav_icons() == 1 & zero synchronous duplicate refresh_resume_suggestions()
        assert len(nav_refresh_calls) == 1, f"Expected 1 _refresh_nav_icons() in __init__, got {len(nav_refresh_calls)}"
        assert sync_resume_calls == [], "refresh_resume_suggestions must not run synchronously during __init__"

        # Showing & running probes still must NOT build watch view
        win.show()
        _flush(qapp)
        assert len(sync_resume_calls) >= 1, "Deferred QTimer.singleShot(0) resume refresh should run on event loop"
        assert win._has_standalone_cinema_window() is False
        assert win._player_for_workspace("cinema") is None
        assert win.page_cinema._watch_built is False
        assert player_win_calls == []

        # Minimizing & restoring StudioWindow pauses & resumes CinemaHeroBanner._auto_timer
        hb = win.page_cinema.hero_banner
        hb.set_items(
            [
                CinemaItem(key="h1", title="测试片一", source_id="s1", source_name="S1"),
                CinemaItem(key="h2", title="测试片二", source_id="s1", source_name="S1"),
            ]
        )
        hb.show()
        _flush(qapp)
        assert hb._auto_timer.isActive() is True
        win.setWindowState(Qt.WindowMinimized)
        _flush(qapp)
        assert hb._auto_timer.isActive() is False
        win.setWindowState(Qt.WindowNoState)
        _flush(qapp)
        assert hb._auto_timer.isActive() is True

        # 3) On first _ensure_watch_view(), watch_view_built fires and StudioWindow binds player signals lazily
        built_events: list[int] = []
        win.page_cinema.watch_view_built.connect(lambda: built_events.append(1))
        win.page_cinema._ensure_watch_view()
        _flush(qapp)
        assert win.page_cinema._watch_built is True
        assert built_events == [1]
        assert len(player_win_calls) == 1
        pwin = win.page_cinema.__dict__["_player_win"]
        assert getattr(pwin, "_studio_win_bound", False) is True
        assert id(win.page_cinema.__dict__["player"]) in win._cinema_progress_bound_ids
    finally:
        win.quit_app(force=True)
        win.deleteLater()
        _flush(qapp)


def test_page_cinema_has_no_top_level_player_imports() -> None:
    tree = ast.parse((REPO_ROOT / "cozone" / "gui" / "studio" / "page_cinema.py").read_text(encoding="utf-8"))
    top_level_imports = [
        node
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module in {"cinema_player", "cinema_player_window"}
    ]
    assert top_level_imports == [], f"Heavy cinema_player imports must be sunk lazily: {top_level_imports}"


def test_hero_banner_auto_timer_pauses_on_hide_and_host_minimize(qapp: QApplication, tmp_path: Path) -> None:
    host_win = QMainWindow()
    cache = _PosterCache(disk_dir=tmp_path / "posters")
    banner = _CinemaHeroBanner(cache, lambda _url: None, lambda: set(), host_win)
    banner.set_items(
        [
            CinemaItem(key="k1", title="影片一", source_id="s1", source_name="S1"),
            CinemaItem(key="k2", title="影片二", source_id="s1", source_name="S1"),
        ]
    )
    host_win.setCentralWidget(banner)
    host_win.resize(960, 400)
    try:
        assert banner._auto_timer.isActive() is False
        host_win.show()
        _flush(qapp)
        assert banner._auto_timer.isActive() is True

        # Minimizing host window immediately pauses _auto_timer
        host_win.setWindowState(Qt.WindowMinimized)
        _flush(qapp)
        assert banner._auto_timer.isActive() is False

        # Restoring host window resumes _auto_timer cleanly
        host_win.setWindowState(Qt.WindowNoState)
        _flush(qapp)
        assert banner._auto_timer.isActive() is True

        # Hiding banner pauses _auto_timer; showing resumes it
        banner.hide()
        _flush(qapp)
        assert banner._auto_timer.isActive() is False

        banner.show()
        _flush(qapp)
        assert banner._auto_timer.isActive() is True

        # Hiding host window pauses _auto_timer
        host_win.hide()
        _flush(qapp)
        assert banner._auto_timer.isActive() is False
    finally:
        banner.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp)


# ======================================================================
# 2. BrowserBridgeServer: Zero Reverse-DNS socket.getfqdn Block
# ======================================================================


def test_browser_bridge_skips_socket_getfqdn_and_serves_ping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_getfqdn(_name: str = "") -> str:
        raise AssertionError("socket.getfqdn must not be called by _BridgeHTTPServer.server_bind()")

    monkeypatch.setattr(socket, "getfqdn", _forbid_getfqdn)
    srv = browser_bridge_mod.BrowserBridgeServer(port=0, base_dir=tmp_path)
    try:
        port = srv.start()
        assert port > 0
        assert srv.running is True
        assert srv._server is not None
        assert srv._server.server_name == "127.0.0.1"
        assert srv._server.server_port == port

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request("GET", "/api/v1/ping")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert body["ok"] is True
            assert body["port"] == port
        finally:
            conn.close()
    finally:
        srv.stop()


# ======================================================================
# 3. LiveHubPage: 0 Idle Qt.Tool Windows, Deferred HealthStore,
#    Single DPI Sync, 75ms Search Debounce & Theme Icon Re-Tint
# ======================================================================


def test_live_page_idle_zero_tool_windows_deferred_health_debounce_and_theme_retint(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_theme = studio_theme.name
    dpi_sync_calls: list[int] = []
    orig_dpi_sync = LiveHubPage._sync_dpi_control_heights

    def _spy_dpi_sync(self) -> None:
        dpi_sync_calls.append(1)
        orig_dpi_sync(self)

    monkeypatch.setattr(LiveHubPage, "_sync_dpi_control_heights", _spy_dpi_sync)

    health_inits: list[int] = []
    real_hs_cls = LiveHealthStore

    def _spy_hs(*args, **kwargs):
        health_inits.append(1)
        return real_hs_cls(tmp_path / "live-health-lazy.json")

    monkeypatch.setattr(page_live_mod, "LiveHealthStore", _spy_hs)

    epg_svc = LiveEpgService(cache_path=tmp_path / "epg-f03.json", logo_dir=tmp_path / "logos-f03")
    studio_theme.apply("obsidian", app=qapp, accent="cobalt", reduced_motion=True)
    page = LiveHubPage(
        _FakeLiveHost(),
        epg_service=epg_svc,
        auto_probe=False,
        prefs_path=tmp_path / "prefs-f03.json",
    )
    try:
        # 1) Construction: single _sync_dpi_control_heights, 0 sync LiveHealthStore disk loads, 0 Qt.Tool windows
        assert len(dpi_sync_calls) == 1, f"Expected 1 _sync_dpi_control_heights in __init__, got {len(dpi_sync_calls)}"
        assert health_inits == [], "LiveHealthStore must not load synchronously in LiveHubPage.__init__"
        for attr in ("_keypad_osd", "_stage_osd", "_fs_epg_bar", "_fs_drawer"):
            assert attr not in page.__dict__, f"Idle LiveHubPage must not eagerly create {attr}"
        tool_children = [
            w for w in page.findChildren(QWidget)
            if w.windowType() == Qt.Tool
        ]
        assert tool_children == [], f"Expected 0 idle Qt.Tool windows, got {tool_children}"

        # Showing schedules deferred async health_store preload without blocking
        page.resize(1200, 760)
        page.show()
        _wait_until(qapp, lambda: page._health_store is not None)
        assert len(health_inits) == 1

        # Theme switch re-tints icons cleanly via _bind_theme_changed AND keeps 0 Qt.Tool windows
        dark_sig = _icon_signature(page._search_icon.icon())
        studio_theme.apply("alabaster", app=qapp, accent="cobalt", reduced_motion=True)
        _flush(qapp)
        light_sig = _icon_signature(page._search_icon.icon())
        assert dark_sig != light_sig, "LiveHubPage icons must re-tint on theme switch"
        for attr in ("_keypad_osd", "_stage_osd", "_fs_epg_bar", "_fs_drawer"):
            assert attr not in page.__dict__, f"Theme switch must not eagerly create {attr}"

        # 2) Search debounce: 75ms single-shot QTimer coalesces rapid typing; direct _apply_filters() is immediate
        channels = (
            _make_live_channel("cctv1", "CCTV-1 综合"),
            _make_live_channel("bbc", "BBC World News", country="英国"),
            _make_live_channel("nhk", "NHK World", country="日本"),
        )
        page.set_channels(channels, "loaded")
        _flush(qapp)
        assert page.channel_list.count() == 3
        assert page._search_debounce_timer.isSingleShot() is True
        assert 60 <= page._search_debounce_timer.interval() <= 90

        filter_calls: list[str] = []
        orig_apply = page._apply_filters

        def _spy_apply(*args, **kwargs):
            filter_calls.append(page.search_edit.text())
            return orig_apply(*args, **kwargs)

        monkeypatch.setattr(page, "_apply_filters", _spy_apply)

        page.search_edit.setText("b")
        page.search_edit.setText("bb")
        page.search_edit.setText("bbc")
        # Debounced: not executed synchronously yet
        assert filter_calls == []
        assert page._search_debounce_timer.isActive() is True

        # After debounce interval (~75ms), fires exactly once with final query
        _wait_until(qapp, lambda: len(filter_calls) == 1, timeout_ms=1500)
        assert filter_calls == ["bbc"]
        assert page.channel_list.count() == 1

        # Direct _apply_filters() is immediate and cancels pending timer
        page.search_edit.setText("nhk")
        assert page._search_debounce_timer.isActive() is True
        page._apply_filters()
        assert page._search_debounce_timer.isActive() is False
        assert page.channel_list.count() == 1
        assert page._visible_channels[0].key == "nhk"

        # Explicit Enter (returnPressed -> search_all_catalogs) is immediate and cancels pending timer
        page.search_edit.setText("BBC")
        assert page._search_debounce_timer.isActive() is True
        page.search_edit.returnPressed.emit()
        assert page._search_debounce_timer.isActive() is False

        # 3) Lazy OSD / drawer construction on first real use
        page._show_stage_osd("测试提示", duration_ms=0)
        assert "_stage_osd" in page.__dict__
        assert page._stage_osd.windowType() == Qt.Tool

        QApplication.sendEvent(page, QKeyEvent(QEvent.KeyPress, Qt.Key_1, Qt.NoModifier, "1"))
        assert "_keypad_osd" in page.__dict__
        assert page._keypad_osd.windowType() == Qt.Tool
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        epg_svc.shutdown()
        studio_theme.apply(orig_theme, app=qapp, accent="cobalt", reduced_motion=True)
        _flush(qapp)


# ======================================================================
# 4. LibraryPage: 0 Idle Lightbox, 0 Init SQLite, Debounced Combos,
#    playback_generation_changed Rebind & Async Coalescing Position Flush
# ======================================================================


def test_library_page_lazy_lightbox_zero_init_sql_rebind_and_async_flush(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    dl = tmp_path / "downloads"
    dl.mkdir(parents=True, exist_ok=True)
    lib = Library(tmp_path / "app" / "library.db")
    host = _FakeLibraryHost(lib, dl)

    sql_calls: list[str] = []
    for method_name in ("search", "count", "stats", "count_new", "platform_options", "all_tags"):
        orig = getattr(lib, method_name)

        def _wrap(fn, name):
            def _inner(*args, **kwargs):
                sql_calls.append(name)
                return fn(*args, **kwargs)

            return _inner

        monkeypatch.setattr(lib, method_name, _wrap(orig, method_name))

    page = LibraryPage(host)
    try:
        # 1) Zero SQLite queries and zero LightboxOverlay / _LightboxHudBar during __init__
        assert sql_calls == [], f"LibraryPage.__init__ ran synchronous SQLite queries: {sql_calls}"
        assert "lightbox" not in page.__dict__
        assert page.findChildren(LightboxOverlay) == []
        assert page.findChildren(_LightboxHudBar) == []

        # Theme switch + hideEvent before lightbox ever opened keeps lightbox unbuilt
        page._on_theme_changed()
        page.show()
        _wait_until(qapp, lambda: page._query_wk is None and page._combos_populated)
        assert "lightbox" not in page.__dict__
        assert page.findChildren(LightboxOverlay) == []
        assert page.findChildren(_LightboxHudBar) == []
        assert len(sql_calls) >= 6

        # 2) Filter combos route uniformly through _on_debounced_filter
        debounced_hits: list[int] = []
        orig_deb = page._on_debounced_filter
        monkeypatch.setattr(
            page,
            "_on_debounced_filter",
            lambda *a, **kw: (debounced_hits.append(1), orig_deb(*a, **kw))[1],
        )
        page.sort_cb.setCurrentIndex(1)
        page.kind_cb.setCurrentIndex(1)
        assert len(debounced_hits) == 2

        # 3) Soft-decode fallback rebind on playback_generation_changed disconnects old _hooked_mp
        class _FakeMP:
            def __init__(self, tag: str) -> None:
                self.tag = tag
                self.positionChanged = _SignalStub()
                self.mediaStatusChanged = _SignalStub()
                self.playbackStateChanged = _SignalStub()
                self.playback_generation_changed = _SignalStub()
                self._pos = 12_000
                self._dur = 120_000

            def position(self) -> int:
                return self._pos

            def duration(self) -> int:
                return self._dur

            def pause(self) -> None:
                pass

            def stop(self) -> None:
                pass

        lb = page.lightbox  # triggers __getattr__ lazy fallback
        assert "lightbox" in page.__dict__
        assert isinstance(lb, LightboxOverlay)

        vid_path = dl / "ep01.mp4"
        vid_path.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        page._active_media_path = str(vid_path)
        lb._media_dur_ms = 120_000

        mp1 = _FakeMP("hw")
        mp2 = _FakeMP("sw")
        lb._mp = mp1
        page._hook_lightbox_player(mp1)
        assert page._hooked_mp is mp1
        assert len(mp1.positionChanged._slots) == 1

        # Trigger playback_generation_changed -> swaps to mp2 and disconnects mp1
        lb._mp = mp2
        mp1.playback_generation_changed.emit(1)
        assert page._hooked_mp is mp2
        assert mp1.positionChanged._slots == []
        assert mp1.mediaStatusChanged._slots == []
        assert mp1.playbackStateChanged._slots == []
        assert len(mp2.positionChanged._slots) == 1

        # Triggering playback_generation_changed with explicit media_player arg also rebinds cleanly
        mp3 = _FakeMP("sw2")
        lb._mp = mp3
        page._on_lightbox_playback_generation_changed(mp3)
        assert page._hooked_mp is mp3
        assert mp2.positionChanged._slots == []
        assert len(mp3.positionChanged._slots) == 1
        # Switch back to mp2 for subsequent position flush checks
        lb._mp = mp2
        mp3.playback_generation_changed.emit(2)
        assert page._hooked_mp is mp2
        assert mp3.positionChanged._slots == []
        assert len(mp2.positionChanged._slots) == 1

        # 4) 3s periodic position writes offload to single background coalescing flusher
        main_tid = threading.get_ident()
        write_records: list[tuple[int, str, int, int]] = []
        orig_save = page._playback_store.save_position

        def _spy_save(path: str, pos_ms: int, dur_ms: int = 0):
            write_records.append((threading.get_ident(), path, int(pos_ms), int(dur_ms)))
            return orig_save(path, pos_ms, dur_ms)

        monkeypatch.setattr(page._playback_store, "save_position", _spy_save)
        page._pos_flusher._writer = _spy_save

        page._last_saved_ts = 0.0
        page._last_saved_pos_ms = 0
        mp2.positionChanged.emit(15_000)
        page._last_saved_ts = 0.0
        mp2.positionChanged.emit(25_000)
        page._last_saved_ts = 0.0
        mp2.positionChanged.emit(35_000)

        page._pos_flusher.flush(timeout=2.0)
        assert write_records, "Background flusher must execute coalesced position writes"
        worker_tids = {tid for tid, _p, _pos, _dur in write_records}
        assert main_tid not in worker_tids, "Periodic 3s position writes must run off the UI thread"
        assert len(worker_tids) == 1, "Flusher must reuse a single background worker thread"
        assert write_records[-1][2] == 35_000
        assert page._playback_store.get_resume_ms(str(vid_path)) == 35_000

        # closeEvent flushes deterministically to disk
        mp2._pos = 48_000
        page.close()
        reloaded = LibraryPlaybackStore(base_dir=tmp_path / "app")
        try:
            assert reloaded.get_resume_ms(str(vid_path)) == 48_000
        finally:
            reloaded.close()
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        _flush(qapp)


# ======================================================================
# 5. EbookHubPage: Lazy Reflow/PDF/Sources & Zero Repeated Slider Scans
# ======================================================================


def test_ebook_hub_page_lazy_views_and_zero_repeated_slider_scans(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = EbookStore(base_dir=tmp_path)
    hub = EbookHubService(app_dir_fn=lambda: tmp_path)
    cover_pool = AsyncCoverPool()

    audit_calls: list[str] = []
    orig_audit = page_ebook_mod.audit_ebook_horizontal_sliders

    def _spy_audit(root: QWidget):
        audit_calls.append(type(root).__name__)
        return orig_audit(root)

    monkeypatch.setattr(page_ebook_mod, "audit_ebook_horizontal_sliders", _spy_audit)

    page = EbookHubPage(store=store, hub=hub, cover_pool=cover_pool)
    try:
        # 1) __init__ builds only default discover view; reflow/pdf/sources/shelf are lazy
        assert "discover_sec" in page.__dict__
        for lazy_attr in ("shelf_sec", "reflow_view", "pdf_view", "sources_sec"):
            assert lazy_attr not in page.__dict__, f"EbookHubPage.__init__ eagerly constructed {lazy_attr}"

        # Repeated showEvent / hideEvent / apply_theme / discover switches perform 0 slider rescans
        audit_calls.clear()
        page.resize(1200, 760)
        page.show()
        _flush(qapp)
        page.hide()
        page.show()
        page.apply_theme()
        page.switch_section("ebook_discover")
        page.switch_section("ebook_discover")
        _flush(qapp)
        assert audit_calls == [], f"Unexpected repeated slider scans on show/switch: {audit_calls}"
        for lazy_attr in ("shelf_sec", "reflow_view", "pdf_view", "sources_sec"):
            assert lazy_attr not in page.__dict__

        # 2) Switching to sources builds ONLY sources_sec once (not reflow/pdf)
        page.switch_section("ebook_sources")
        _flush(qapp)
        assert "sources_sec" in page.__dict__
        assert "reflow_view" not in page.__dict__
        assert "pdf_view" not in page.__dict__
        sources_scans = list(audit_calls)
        page.switch_section("ebook_discover")
        page.switch_section("ebook_sources")
        assert audit_calls == sources_scans, "Re-entering sources must not rescan QSlider subtree"

        # 3) Switching to reader lazily builds reflow_view once & binds progress_slider click-to-jump
        page.switch_section("ebook_reader")
        _flush(qapp)
        assert "reflow_view" in page.__dict__
        assert "pdf_view" not in page.__dict__
        assert page.reflow_view.progress_slider.property("_ebook_click_jump_installed") is True
        after_reflow_scans = list(audit_calls)
        page.switch_section("ebook_discover")
        page.switch_section("ebook_reader")
        assert audit_calls == after_reflow_scans, "Re-entering reader must not rescan QSlider subtree"

        # 4) Accessing pdf_view via __getattr__ lazily constructs it & binds page_slider click-to-jump once
        pdf = page.pdf_view
        assert "pdf_view" in page.__dict__
        assert pdf.page_slider.property("_ebook_click_jump_installed") is True
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        cover_pool.shutdown()
        store.close()
        _flush(qapp)


# ======================================================================
# 6. Static Hygiene Gate Across All F03-Owned Files
# ======================================================================


def test_f03_owned_files_static_hygiene() -> None:
    hex_re = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b")
    studio_paths = (
        REPO_ROOT / "cozone/gui/studio/window.py",
        REPO_ROOT / "cozone/gui/studio/page_cinema.py",
        REPO_ROOT / "cozone/gui/studio/cinema_poster_wall.py",
        REPO_ROOT / "cozone/gui/studio/page_live.py",
        REPO_ROOT / "cozone/gui/studio/page_library.py",
        REPO_ROOT / "cozone/gui/studio/page_ebook.py",
    )
    all_paths = studio_paths + (REPO_ROOT / "cozone/core/browser_bridge.py",)

    for path in all_paths:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}"
        assert b"\r\n" not in raw, f"CRLF found in {path}"
        src = raw.decode("utf-8")
        tree = ast.parse(src, filename=str(path))
        if path in studio_paths:
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    assert not hex_re.search(node.value), f"Hardcoded hex in {path}:{node.lineno}: {node.value!r}"
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "setToolTip"
                    and node.args
                    and isinstance(node.args[-1], ast.Constant)
                    and isinstance(node.args[-1].value, str)
                ):
                    vis = re.sub(r"\s+", "", node.args[-1].value)
                    assert len(vis) <= 20, f"Tooltip > 20 chars in {path}:{node.lineno}: {node.args[-1].value!r}"

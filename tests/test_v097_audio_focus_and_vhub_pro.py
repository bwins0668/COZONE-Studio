"""COZONE v0.97.0 global media focus bus, muted hover preview, federated vhub search & failover gate tests.

Strictly 100% offline: zero public network requests, all env/app_dir isolated under ``tmp_path``,
synthetic fixture keys/URLs only, and deterministic teardown with ``reset_media_focus_for_tests()``.
"""
from __future__ import annotations

import ast
import ctypes
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QGuiApplication, QImage, QPainter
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
    """Isolate env paths & app_dir() under tmp_path, and always reset focus/health state on teardown."""
    from cozone.core import db_credentials, settings, vhub_registry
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
    monkeypatch.setattr(vhub_registry, "app_dir", lambda: app_root)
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
    vhub_registry.health_tracker().reset()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()
        vhub_registry.health_tracker().reset()


class _FakeMp(QObject):
    """Offline in-memory QMediaPlayer stand-in."""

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
        self.play_calls = 0
        self.pause_calls = 0
        self.stop_calls = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState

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
        self.play_calls += 1
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self.pause_calls += 1
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.stop_calls += 1
        self.pos = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.playbackStateChanged.emit(self._state)

    def setSource(self, _url) -> None:  # noqa: N802
        pass

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


class _FakeLivePlayer(QWidget):
    """Lightweight offline player stand-in for LiveHubPage._ensure_player."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._playing = False
        self.play_episode_calls = 0
        self.pause_calls = 0
        self.stop_calls = 0

    def set_live_mode(self, _enabled: bool) -> None:
        pass

    def set_live_channel(self, _name: str) -> None:
        pass

    def set_live_lines(self, _lines, active_key: str = "") -> None:
        _ = active_key

    def play_episode(self, _item, _route, _ep, *, headers=None, **_kw) -> bool:
        _ = headers
        self.play_episode_calls += 1
        self._playing = True
        return True

    def is_playing(self) -> bool:
        return self._playing

    def toggle_play(self) -> None:
        self._playing = not self._playing
        if not self._playing:
            self.pause_calls += 1

    def stop_playback(self, *, keep_fullscreen: bool = False) -> None:
        _ = keep_fullscreen
        self._playing = False
        self.stop_calls += 1

    def exit_fullscreen(self) -> None:
        pass

    def shutdown(self) -> None:
        self._playing = False


class _FakePiPPlayer:
    """Offline player stand-in attached to MiniPiPWindow."""

    def __init__(self, *, playing: bool = False) -> None:
        self._playing = bool(playing)
        self.pause_calls = 0
        self.toggle_calls = 0

    def is_playing(self) -> bool:
        return self._playing

    def toggle_play(self) -> None:
        self.toggle_calls += 1
        self._playing = not self._playing

    def pause_if_playing(self) -> None:
        if self._playing:
            self._playing = False
            self.pause_calls += 1

    def video_sink(self):
        return None


class _SpyPainter(QPainter):
    """QPainter subclass capturing every drawText string for card delegate assertions."""

    def __init__(self, device) -> None:
        super().__init__(device)
        self.drawn_texts: list[str] = []

    def drawText(self, *args, **kwargs):  # noqa: N802
        for arg in args:
            if isinstance(arg, str):
                self.drawn_texts.append(arg)
        return super().drawText(*args, **kwargs)


def _make_studio_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cozone.core.settings import Settings
    from cozone.gui.studio import window as window_mod

    monkeypatch.setattr(window_mod, "app_dir", lambda: tmp_path / "app")
    opts = Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = False
    opts.health_probe = False
    win = window_mod.StudioWindow(opts)
    if getattr(win, "page_cinema", None) is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    return win


def _stub_isolated_play_episode(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from cozone.gui.studio.javdb_player_host import _IsolatedCinemaPlayer

    calls: list[dict[str, Any]] = []

    def _play_episode(self, item, route, ep, *, resume_ms=0, headers=None, **_kw) -> bool:
        if self._mp is None:
            self._mp = _FakeMp(self)
        self._cur_item = item
        self._cur_route = route
        self._cur_episode = ep
        self._playback_generation += 1
        self._dur_ms = self._mp.dur
        self._mp.pos = int(resume_ms or 0)
        self._mp.play()
        calls.append({"item": item, "url": ep.url, "resume_ms": resume_ms, "headers": headers})
        self.playback_generation_changed.emit(self._playback_generation)
        return True

    monkeypatch.setattr(_IsolatedCinemaPlayer, "play_episode", _play_episode)
    return calls


def _send_wm_nchittest(window: QWidget, target: QWidget, local_pt: QPoint | None = None) -> int:
    from ctypes import wintypes

    pt = target.rect().center() if local_pt is None else local_pt
    global_pt = target.mapToGlobal(pt)
    dpr = float(window.devicePixelRatioF() or 1.0)
    sx = int(round(global_pt.x() * dpr))
    sy = int(round(global_pt.y() * dpr))
    lparam = ((sy & 0xFFFF) << 16) | (sx & 0xFFFF)
    send_msg = ctypes.windll.user32.SendMessageW
    send_msg.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    send_msg.restype = ctypes.c_ssize_t
    return int(send_msg(int(window.winId()), 0x0084, 0, lparam))


def _make_fake_vhub_adapters(
    *,
    barrier: threading.Barrier | None = None,
):
    """Build synthetic offline VhubSiteAdapter subclasses with zero real site names/URLs."""
    from cozone.core.vhub_models import (
        VhubCatalogPage,
        VhubCategory,
        VhubSiteAdapter,
        VhubStreamResult,
        VhubVideoItem,
    )

    class _FixtureAdapter(VhubSiteAdapter):
        def __init__(
            self,
            key: str,
            title: str,
            mirrors: tuple[str, ...],
            items: tuple[VhubVideoItem, ...],
            *,
            req_we_cat: bool = False,
            req_we_stream: bool = False,
            use_barrier: threading.Barrier | None = None,
        ) -> None:
            self.key = key
            self.title = title
            self.mirrors = mirrors
            self.requires_webengine_catalog = req_we_cat
            self.requires_webengine_stream = req_we_stream
            self._items = items
            self._barrier = use_barrier
            self.fetch_calls: list[dict[str, Any]] = []
            self.resolve_calls: list[str] = []

        def categories(self) -> list[VhubCategory]:
            return [VhubCategory("all", "最新")]

        def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
            return f"{(base or self.active_base).rstrip('/')}/list?cat={category}&p={page}"

        def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
            return f"{(base or self.active_base).rstrip('/')}/search?q={query}&p={page}"

        def fetch_catalog(
            self,
            category: str = "",
            page: int = 1,
            *,
            query: str = "",
            session: Any = None,
            cookies: dict[str, str] | None = None,
            stop=None,
        ) -> VhubCatalogPage:
            _ = (session, cookies, stop)
            self.fetch_calls.append({"category": category, "page": page, "query": query})
            if self._barrier is not None and query:
                self._barrier.wait()
            return VhubCatalogPage(
                site_key=self.key,
                items=self._items,
                page=max(1, int(page or 1)),
                has_next=False,
                categories=tuple(self.categories()),
            )

        def resolve_stream_static(self, item: VhubVideoItem, **_kw) -> VhubStreamResult | None:
            self.resolve_calls.append(item.url)
            return VhubStreamResult(
                url=f"{self.active_base}/streams/{item.video_id}/playlist.m3u8",
                headers={"Referer": item.url},
                is_hls=True,
                title=item.title,
                code=item.code,
            )

    items_a = (
        VhubVideoItem(
            site_key="site_a",
            video_id="a-101",
            title="测试影片甲 01",
            url="https://fixture-a.example/v/101",
            cover_url="https://fixture-a.example/c/101.jpg",
            duration="12:34",
            badge="HD",
            code="DEMO-101",
            preview_url="https://fixture-a.example/p/101.mp4",
        ),
        VhubVideoItem(
            site_key="site_a",
            video_id="shared-01",
            title="重复影片来源甲",
            url="https://shared-cdn.example/v/dup#from-a",
            cover_url="https://fixture-a.example/c/dup.jpg",
            duration="08:20",
            code="DEMO-999",
            preview_url="https://fixture-a.example/p/dup.mp4",
        ),
    )
    items_b = (
        VhubVideoItem(
            site_key="site_b",
            video_id="shared-02",
            title="重复影片来源乙",
            url="https://SHARED-CDN.EXAMPLE/v/dup/",
            cover_url="https://fixture-b.example/c/dup.jpg",
            duration="08:20",
            code="DEMO-999",
        ),
        VhubVideoItem(
            site_key="site_b",
            video_id="b-202",
            title="测试影片乙 02",
            url="https://fixture-b.example/v/202",
            cover_url="https://fixture-b.example/c/202.jpg",
            duration="15:00",
            badge="4K",
            code="DEMO-202",
            preview_url="https://fixture-b.example/p/202.mp4",
        ),
    )
    items_dyn = (
        VhubVideoItem(
            site_key="site_dyn",
            video_id="dyn-303",
            title="动态源测试影片 03",
            url="https://fixture-dyn.example/v/303",
            cover_url="https://fixture-dyn.example/c/303.jpg",
            duration="20:00",
            code="DEMO-303",
        ),
    )

    ad_a = _FixtureAdapter(
        "site_a",
        "源甲",
        ("https://fixture-a.example",),
        items_a,
        req_we_cat=False,
        req_we_stream=False,
        use_barrier=barrier,
    )
    ad_b = _FixtureAdapter(
        "site_b",
        "源乙",
        ("https://fixture-b.example",),
        items_b,
        req_we_cat=False,
        req_we_stream=False,
        use_barrier=barrier,
    )
    ad_dyn = _FixtureAdapter(
        "site_dyn",
        "动态源丙",
        ("https://fixture-dyn.example",),
        items_dyn,
        req_we_cat=True,
        req_we_stream=True,
    )
    return ad_a, ad_b, ad_dyn


def _install_fake_vhub_registry(monkeypatch: pytest.MonkeyPatch, adapters: list[Any]) -> None:
    from cozone.core import vhub_registry

    monkeypatch.setattr(vhub_registry, "_BUILTIN_REGS", {})
    monkeypatch.setattr(vhub_registry, "_CUSTOM_ADAPTER_CACHE", {})
    monkeypatch.setattr(vhub_registry, "create_builtin_adapters", lambda: list(adapters))
    vhub_registry.health_tracker().reset()


# --------------------------------------------------------------------------- 1. MediaFocusBus unit tests


def test_media_focus_bus_unit_semantics_deleted_widget_and_reentrancy() -> None:
    """MediaFocusBus enforces single owner, swallows deleted-widget errors, and handles re-entrancy safely."""
    from cozone.gui.studio import media_focus as mf

    # Cold-boot purity: media_focus.py must remain pure stdlib (zero PySide6 / Qt imports).
    src_path = Path(mf.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert not any(name.startswith(("PySide6", "PyQt", "qt")) for name in imported)

    assert mf.active_media_owner() is None

    events: list[str | None] = []
    unsub = mf.subscribe_focus_changed(events.append)

    pauses: list[str] = []
    mf.claim_media_focus("music", lambda: pauses.append("music_v1"))
    assert mf.active_media_owner() == "music"
    assert events == ["music"]
    assert pauses == []

    # Same-owner re-claim updates pause_cb without pausing self or emitting duplicate change.
    mf.claim_media_focus("music", lambda: pauses.append("music_v2"))
    assert mf.active_media_owner() == "music"
    assert pauses == []
    assert events == ["music"]

    # Switching owner invokes updated pause_cb of previous owner and notifies listeners.
    mf.claim_media_focus("cinema", lambda: pauses.append("cinema_v1"))
    assert mf.active_media_owner() == "cinema"
    assert pauses == ["music_v2"]
    assert events == ["music", "cinema"]

    # Deleted Qt C++ widget RuntimeError inside pause_cb and subscriber is swallowed cleanly.
    def _deleted_pause() -> None:
        raise RuntimeError("Internal C++ object (QWidget) already deleted.")

    def _deleted_listener(_owner: str | None) -> None:
        raise RuntimeError("Internal C++ object (StudioWindow) already deleted.")

    unsub_bad = mf.subscribe_focus_changed(_deleted_listener)
    mf.claim_media_focus("live", _deleted_pause)
    mf.claim_media_focus("portal", lambda: pauses.append("portal_v1"))
    assert mf.active_media_owner() == "portal"
    assert events[-2:] == ["live", "portal"]
    unsub_bad()

    # Re-entrant Case A: pause_cb calls release_media_focus on its own key -> active owner stays new owner.
    def _reentrant_release() -> None:
        pauses.append("reentrant_release")
        mf.release_media_focus("music")

    mf.claim_media_focus("music", _reentrant_release)
    mf.claim_media_focus("cinema", lambda: pauses.append("cinema_after_release"))
    assert mf.active_media_owner() == "cinema"
    assert "reentrant_release" in pauses

    # Re-entrant Case B: pause_cb attempts to re-claim itself -> guarded, does not deadlock or hijack.
    def _reentrant_self_claim() -> None:
        pauses.append("reentrant_self_claim")
        mf.claim_media_focus("music", _reentrant_self_claim)

    mf.claim_media_focus("music", _reentrant_self_claim)
    mf.claim_media_focus("live", lambda: pauses.append("live_after_self"))
    assert mf.active_media_owner() == "live"
    assert "reentrant_self_claim" in pauses

    # Re-entrant Case C: pause_cb hands off to a third owner -> no deadlock and final owner is authoritative.
    def _reentrant_handoff() -> None:
        pauses.append("reentrant_handoff")
        mf.claim_media_focus("portal", lambda: pauses.append("portal_handoff"))

    mf.claim_media_focus("music", _reentrant_handoff)
    mf.claim_media_focus("cinema", lambda: pauses.append("cinema_overridden"))
    assert mf.active_media_owner() == "portal"
    assert "reentrant_handoff" in pauses

    # Releasing a non-active owner is a no-op; releasing the active owner clears to None.
    mf.release_media_focus("music")
    assert mf.active_media_owner() == "portal"
    mf.release_media_focus("portal")
    assert mf.active_media_owner() is None
    assert events[-1] is None

    # Idempotent unsubscribe stops future notifications.
    count_before = len(events)
    unsub()
    unsub()
    mf.claim_media_focus("music", None)
    assert len(events) == count_before


# --------------------------------------------------------------------------- 2. Cross-workspace audio focus integration


def test_studio_cross_workspace_media_focus_and_cold_boot_lazy_hydration(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """StudioWindow arbitrates focus across Music/Cinema/Live/Portal/PiP while keeping cold-boot lazy hydration."""
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.free_music_hub import FreeMusicHub
    from cozone.core.javdb_models import JavdbStreamCandidate
    from cozone.core.live_catalog import LiveChannel
    from cozone.gui.studio import media_focus as mf
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow
    from cozone.gui.studio.page_cnhifi import CnHifiStandalonePage
    from cozone.gui.studio.page_music import _MusicQueueTrack

    _stub_isolated_play_episode(monkeypatch)
    monkeypatch.setattr(FreeMusicHub, "featured_cards", lambda _self, _cat="all": [])
    monkeypatch.setattr(CnHifiStandalonePage, "_hydrate_covers_async", lambda _self, *_a, **_kw: None)
    win = _make_studio_window(tmp_path, monkeypatch)
    portal_win: JavdbPlayerWindow | None = None
    try:
        # Cold-boot lazy hydration must stay strictly untouched.
        assert win._pip_window is None
        assert win._page_discover is None
        assert win.page_music is None
        assert win.page_live is None

        # Hydrate MusicHubPage via StudioWindow's lazy factory (keeps _pip_window & _page_discover None).
        music = win._ensure_music_page()
        assert win._pip_window is None
        assert win._page_discover is None
        music._player = None
        music._queue = [
            _MusicQueueTrack(
                track_id="trk-01",
                title="测试乐曲",
                artist="测试乐手",
                url="https://fixture-music.example/track-01.flac",
                source="local",
            )
        ]
        music._queue_index = 0
        # Ensure we are not on music workspace so mini_player displays active playback state.
        assert win._current_workspace == "cinema"

        # Start music -> claims "music" and shows playing on mini_player.
        music.toggle_play()
        qapp.processEvents()
        assert music.is_playing() is True
        assert mf.active_media_owner() == "music"
        assert win.mini_player._playing is True
        assert win._pip_window is None
        assert win._page_discover is None

        # 1. Playing in CinemaHubPage pauses active music and refreshes mini_player.
        cinema_mp = _FakeMp(win.page_cinema.player)
        win.page_cinema.player._mp = cinema_mp
        win.page_cinema._hook_player_media_state()
        cinema_mp.play()
        qapp.processEvents()
        assert mf.active_media_owner() == "cinema"
        assert music.is_playing() is False
        assert win.mini_player._playing is False
        assert win._pip_window is None
        assert win._page_discover is None

        # 2. Resuming music pauses non-fullscreen CinemaHubPage.
        assert win._cinema_fullscreen is False
        music.toggle_play()
        qapp.processEvents()
        assert mf.active_media_owner() == "music"
        assert music.is_playing() is True
        assert win.mini_player._playing is True
        assert cinema_mp.playbackState() == QMediaPlayer.PlaybackState.PausedState
        assert cinema_mp.pause_calls >= 1

        # Verify fullscreen CinemaHubPage is protected when _on_media_focus_changed fires.
        cinema_mp.play()
        mf.release_media_focus("cinema")
        win._cinema_fullscreen = True
        cinema_pauses_before = cinema_mp.pause_calls
        win._on_media_focus_changed("music")
        assert cinema_mp.pause_calls == cinema_pauses_before
        win._cinema_fullscreen = False
        cinema_mp.pause()

        # 3. Playing in LiveHubPage pauses active music and refreshes mini_player.
        live = win._ensure_live_page()
        assert win._pip_window is None
        assert win._page_discover is None
        fake_live_player = _FakeLivePlayer(live)
        live._player = fake_live_player
        monkeypatch.setattr(live, "_ensure_player", lambda: fake_live_player)
        ch = LiveChannel(
            key="live-fixture-1",
            name="测试频道 1",
            provider="fixture",
            country="CN",
            language="zh",
            category="news",
            url="https://fixture-live.example/ch1/index.m3u8",
            source_type="hls",
        )
        live._channels = [ch]
        live._play_channel(ch, reset_auto=True)
        qapp.processEvents()
        assert mf.active_media_owner() == "live"
        assert fake_live_player.is_playing() is True
        assert music.is_playing() is False
        assert win.mini_player._playing is False
        assert win._pip_window is None
        assert win._page_discover is None

        # 4. Resuming music pauses non-fullscreen LiveHubPage.
        assert win._live_fullscreen is False
        music.toggle_play()
        qapp.processEvents()
        assert mf.active_media_owner() == "music"
        assert music.is_playing() is True
        assert fake_live_player.is_playing() is False
        assert fake_live_player.pause_calls >= 1

        # 5. Playing in JavdbPlayerWindow (portal) pauses active music and refreshes mini_player.
        portal_win = JavdbPlayerWindow(lambda: None, parent_window=win)
        item = CinemaItem(
            key="portal-k1",
            title="DEMO-101 测试影片",
            source_id="portal",
            source_name="Portal",
            vod_id="portal-1",
            remarks="DEMO-101 · 60 分钟",
        )
        cand = JavdbStreamCandidate(
            url="https://fixture-portal.example/s1/index.m3u8",
            label="线路 1",
            kind="full",
            quality="1080p",
        )
        assert portal_win.play(item, [cand], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert mf.active_media_owner() == "portal"
        assert music.is_playing() is False
        assert win.mini_player._playing is False
        portal_mp = portal_win.player._mp
        assert isinstance(portal_mp, _FakeMp)
        assert portal_mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        # Lazy hydration STILL intact after all cinema/live/portal transitions!
        assert win._pip_window is None
        assert win._page_discover is None

        # Resuming music pauses active portal player.
        music.toggle_play()
        qapp.processEvents()
        assert mf.active_media_owner() == "music"
        assert music.is_playing() is True
        assert portal_mp.playbackState() == QMediaPlayer.PlaybackState.PausedState

        # 6. Active MiniPiPWindow: resuming PiP pauses music; resuming music pauses active PiP.
        pip = win.pip_window
        fake_pip_player = _FakePiPPlayer(playing=False)
        pip.attach("cinema", fake_pip_player, title="小窗测试")
        assert pip.is_active is True

        pip._on_toggle_play()
        qapp.processEvents()
        assert fake_pip_player.is_playing() is True
        assert mf.active_media_owner() == "pip"
        assert music.is_playing() is False
        assert win.mini_player._playing is False

        music.toggle_play()
        qapp.processEvents()
        assert mf.active_media_owner() == "music"
        assert music.is_playing() is True
        assert fake_pip_player.is_playing() is False
        assert fake_pip_player.pause_calls >= 1

        pip.detach()
        assert pip.is_active is False
        assert win._page_discover is None
    finally:
        if portal_win is not None:
            portal_win.shutdown()
            portal_win.deleteLater()
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. Vhub Muted Hover Preview


def test_vhub_muted_hover_preview_activation_focus_isolation_and_teardowns(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Muted hover preview activates after 450ms without claiming MediaFocusBus and tears down on every trigger."""
    from cozone.core.vhub_models import VhubVideoItem
    from cozone.gui.studio import media_focus as mf
    from cozone.gui.studio import vhub_section as vs
    from cozone.gui.studio import vhub_widgets as vw

    assert vw.HOVER_PREVIEW_DELAY_MS == 450
    assert vs.VhubSection.HOVER_PREVIEW_DELAY_MS == 450

    ad_a, ad_b, _ = _make_fake_vhub_adapters()
    # Provide enough cards so the vertical scrollbar has a non-zero scroll range for scroll teardown test.
    many_items = tuple(
        VhubVideoItem(
            site_key="site_a",
            video_id=f"a-{i:03d}",
            title=f"悬停测试影片 {i:03d}",
            url=f"https://fixture-a.example/v/{i:03d}",
            cover_url=f"https://fixture-a.example/c/{i:03d}.jpg",
            duration="10:00",
            code=f"DEMO-{i:03d}",
            preview_url=f"https://fixture-a.example/p/{i:03d}.mp4",
        )
        for i in range(18)
    )
    ad_a._items = many_items
    _install_fake_vhub_registry(monkeypatch, [ad_a, ad_b])
    monkeypatch.setattr(vs, "webengine_available", lambda: False)

    # Stub stream resolver so card-click teardown doesn't spawn background network work.
    resolve_requests: list[Any] = []
    section = vs.VhubSection()
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        section.stream_resolver,
        "resolve_async",
        lambda item, **kw: (resolve_requests.append((item, kw)), "req-stub-1")[1],
    )
    monkeypatch.setattr(section.stream_resolver, "cancel", lambda _rid: None)

    try:
        section.resize(820, 420)
        section.show()
        section._select_source("site_a", force_reload=False)
        section.card_model.set_items(many_items)
        section.body_stack.setCurrentWidget(section.card_view)
        qapp.processEvents()

        # Default preview toggle is OFF -> hovering must not activate preview.
        assert section.preview_btn.isChecked() is False
        section.card_view._set_hovered_row(0)
        QTest.qWait(520)
        assert section.is_preview_active is False
        section.card_view._set_hovered_row(-1)

        # Claim global media focus for music before enabling hover preview.
        music_pauses: list[int] = []
        mf.claim_media_focus("music", lambda: music_pauses.append(1))
        assert mf.active_media_owner() == "music"

        # Enable preview_btn and hover row 0 -> pending immediately, active after 450ms dwell.
        section.preview_btn.setChecked(True)
        qapp.processEvents()

        def _activate_row(row: int) -> None:
            section.card_view._set_hovered_row(row)
            assert section.is_preview_active is False
            assert section._hover_preview.is_pending is True
            assert _wait_until(qapp, lambda: section.is_preview_active, timeout_s=2.0)
            assert section.active_preview_row == row
            assert section.active_preview_url == many_items[row].preview_url

        t0 = time.monotonic()
        _activate_row(0)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms >= 380.0, f"Preview activated too early ({elapsed_ms:.1f}ms < 450ms delay)"

        # CRITICAL: muted hover preview must NEVER claim MediaFocusBus or pause active music!
        assert mf.active_media_owner() == "music"
        assert music_pauses == []

        # Teardown 1: Mouse leave event on viewport -> 0ms teardown.
        QCoreApplication.sendEvent(section.card_view.viewport(), QEvent(QEvent.Leave))
        assert section.is_preview_active is False
        assert section.active_preview_row == -1

        # Teardown 2: Moving hover to another row -> immediate teardown of previous row.
        _activate_row(0)
        section.card_view._set_hovered_row(1)
        assert section.is_preview_active is False
        assert section._hover_preview.is_pending is True
        section.card_view._set_hovered_row(-1)

        # Teardown 3: Scrollbar valueChanged -> 0ms teardown.
        _activate_row(0)
        sb = section.card_view.verticalScrollBar()
        assert sb.maximum() > 0
        sb.setValue(min(sb.maximum(), 60))
        qapp.processEvents()
        assert section.is_preview_active is False
        sb.setValue(0)
        section.card_view._set_hovered_row(-1)
        qapp.processEvents()

        # Teardown 4: Toggling preview_btn off -> 0ms teardown.
        _activate_row(0)
        section.preview_btn.setChecked(False)
        assert section.is_preview_active is False
        section.card_view._set_hovered_row(-1)
        section.preview_btn.setChecked(True)

        # Teardown 5: Source switch -> 0ms teardown.
        _activate_row(0)
        section._select_source("site_b", force_reload=False)
        assert section.is_preview_active is False

        # Restore site_a cards for remaining teardown triggers.
        section._select_source("site_a", force_reload=False)
        section.card_model.set_items(many_items)
        section.body_stack.setCurrentWidget(section.card_view)
        section.card_view._set_hovered_row(-1)
        qapp.processEvents()

        # Teardown 6: Card click -> 0ms teardown.
        _activate_row(0)
        section._on_card_clicked(section.card_model.index(0, 0))
        assert section.is_preview_active is False
        assert len(resolve_requests) == 1
        section._cancel_stream_resolve(silent=True)
        section.card_view._set_hovered_row(-1)

        # Teardown 7: on_leave() -> 0ms teardown.
        _activate_row(0)
        section.on_leave()
        assert section.is_preview_active is False
        section.card_view._set_hovered_row(-1)

        # Teardown 8: shutdown() -> 0ms teardown & LocalCinemaProxy stopped/cleared.
        _activate_row(0)
        assert section._hover_preview._proxy is not None
        section.shutdown()
        assert section.is_preview_active is False
        assert section._hover_preview._proxy is None

        # Active music was NEVER interrupted across the entire lifecycle.
        assert mf.active_media_owner() == "music"
        assert music_pauses == []
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


def test_vhub_card_delegate_no_static_preview_available_text(qapp: QApplication) -> None:
    """Static '静音预览可用' text is gone from code & card painting; '静音预览' only paints while active."""
    from cozone.core.vhub_models import VhubVideoItem
    from cozone.gui.studio import vhub_widgets as vw

    src = Path(vw.__file__).resolve().read_text(encoding="utf-8")
    assert "静音预览可用" not in src

    model = vw.VhubCardModel()
    item = VhubVideoItem(
        site_key="site_a",
        video_id="a-1",
        title="卡片绘制测试",
        url="https://fixture-a.example/v/1",
        cover_url="https://fixture-a.example/c/1.jpg",
        duration="09:15",
        badge="HD",
        preview_url="https://fixture-a.example/p/1.mp4",
    )
    model.set_items([item])

    preview_row = [-1]
    delegate = vw.VhubCardDelegate()
    delegate.set_card_metrics(260, 146, 54, 272, 212)
    delegate.set_preview_enabled(True)
    delegate.set_providers(
        hover_provider=lambda _r: 1.0,
        preview_row_provider=lambda: preview_row[0],
        site_label_provider=lambda _it: "源甲",
    )

    def _paint_and_collect() -> list[str]:
        canvas = QImage(300, 240, QImage.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.transparent)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 272, 212)
        opt.state = QStyle.State_Enabled | QStyle.State_MouseOver
        opt.font = qapp.font()
        painter = _SpyPainter(canvas)
        try:
            delegate.paint(painter, opt, model.index(0, 0))
            return list(painter.drawn_texts)
        finally:
            painter.end()

    # Hovered card with preview_btn enabled, before preview activates: no static text.
    texts_idle = _paint_and_collect()
    assert not any("静音预览可用" in t for t in texts_idle)
    assert "静音预览" not in texts_idle
    assert "源甲" in texts_idle

    # While preview is actively running on row 0: compact '静音预览' badge paints, never '静音预览可用'.
    preview_row[0] = 0
    texts_active = _paint_and_collect()
    assert not any("静音预览可用" in t for t in texts_active)
    assert "静音预览" in texts_active


# --------------------------------------------------------------------------- 4. Federated 本站 / 全源 Search


def test_vhub_search_controls_accessibility_and_frameless_hittest(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """search_edit has empty placeholder + accessibleName; vhubSearchScopeBtn toggles & returns HTCLIENT."""
    from cozone.gui.studio import db_portal
    from cozone.gui.studio import vhub_section as vs
    from cozone.gui.studio.db_section import DbSectionProvider, register_db_section, reset_db_sections

    ad_a, ad_b, _ = _make_fake_vhub_adapters()
    _install_fake_vhub_registry(monkeypatch, [ad_a, ad_b])
    monkeypatch.setattr(vs, "webengine_available", lambda: False)

    win = _make_studio_window(tmp_path, monkeypatch)
    created_section: list[vs.VhubSection] = []

    def _make_vhub(_portal):
        sec = vs.VhubSection()
        monkeypatch.setattr(sec.covers, "want", lambda *_a, **_kw: None)
        monkeypatch.setattr(sec, "_load_catalog", lambda: None)
        created_section.append(sec)
        return sec

    reset_db_sections()
    register_db_section(DbSectionProvider(key="vhub", title="聚合视频", order=1, factory=_make_vhub))
    portal = None
    try:
        win._frameless = True
        win.omnibar.set_frameless_controls(True)
        win.resize(1260, 820)
        win.show()
        qapp.processEvents()

        portal = db_portal.open_portal(win)
        qapp.processEvents()
        assert portal is not None and portal.isVisible()
        assert len(created_section) == 1
        sec = created_section[0]

        # Input copy-guard contract: empty placeholder + non-empty accessibleName.
        assert sec.search_edit.placeholderText() == ""
        assert sec.search_edit.accessibleName().strip() != ""

        # Scope toggle defaults to 本站 (unchecked), toggles to 全源 (checked).
        scope_btn = sec.search_scope_btn
        assert scope_btn.objectName() == "vhubSearchScopeBtn"
        assert scope_btn.isCheckable() is True
        assert scope_btn.isChecked() is False
        assert scope_btn.text() == "本站"
        assert len(scope_btn.toolTip()) <= 20

        scope_btn.click()
        assert scope_btn.isChecked() is True
        assert scope_btn.text() == "全源"
        scope_btn.click()
        assert scope_btn.isChecked() is False
        assert scope_btn.text() == "本站"

        # Frameless hit-testing: vhubSearchScopeBtn MUST NOT be hijacked as titlebar drag (HTCLIENT).
        rect = scope_btn.rect()
        assert scope_btn.isVisible() and rect.width() > 6 and rect.height() > 6
        cy = rect.center().y()
        for pt in (QPoint(rect.left() + 3, cy), rect.center(), QPoint(rect.right() - 3, cy)):
            studio_pt = scope_btn.mapTo(win, pt)
            assert win._is_titlebar_drag_point(studio_pt) is False

        if sys.platform == "win32":
            from ctypes import wintypes

            # Exercise StudioWindow.nativeEvent WM_NCHITTEST directly:
            # - On vhubSearchScopeBtn, must fall through to client hit-test (HTCLIENT = 1), NOT HTCAPTION (2).
            # - On empty DbPortalBar drag space, must return (True, 2) (HTCAPTION).
            def _nchittest_via_native_event(target_widget: QWidget, local_pt: QPoint) -> tuple[bool, int]:
                studio_pt = target_widget.mapTo(win, local_pt)
                dpr = float(win.devicePixelRatioF() or 1.0)
                sx = int(round((win.geometry().left() + studio_pt.x()) * dpr))
                sy = int(round((win.geometry().top() + studio_pt.y()) * dpr))
                msg = wintypes.MSG()
                msg.message = 0x0084
                msg.lParam = ((sy & 0xFFFF) << 16) | (sx & 0xFFFF)
                with monkeypatch.context() as mp:
                    mp.setattr(QWidget, "nativeEvent", lambda _s, _et, _m: (False, 1))
                    return win.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg))

            handled_btn, hit_btn = _nchittest_via_native_event(scope_btn, rect.center())
            assert handled_btn is False and hit_btn == 1

            bar = portal.portal_bar
            seg_geom = bar.segment.geometry()
            exit_geom = bar.exit_btn.geometry()
            empty_bar_pt = QPoint((seg_geom.right() + exit_geom.left()) // 2, bar.rect().center().y())
            handled_bar, hit_bar = _nchittest_via_native_event(bar, empty_bar_pt)
            assert handled_bar is True and hit_bar == 2

            if QGuiApplication.platformName().lower() == "windows":
                assert _send_wm_nchittest(win, scope_btn) == 1
    finally:
        db_portal.close_portal(win)
        reset_db_sections()
        db_portal.register_default_db_sections()
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


def test_vhub_federated_search_concurrent_dedup_lite_skip_badge_and_cross_site_resolve(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全源 mode queries adapters concurrently, deduplicates URLs, skips non-Lite, tags & resolves cross-site."""
    from cozone.gui.studio import vhub_section as vs

    # Barrier(2) guarantees site_a and site_b execute concurrently (would raise BrokenBarrierError if serial).
    barrier = threading.Barrier(2, timeout=3.0)
    ad_a, ad_b, ad_dyn = _make_fake_vhub_adapters(barrier=barrier)
    _install_fake_vhub_registry(monkeypatch, [ad_a, ad_b, ad_dyn])
    # Simulate Lite / WebEngine unavailable.
    monkeypatch.setattr(vs, "webengine_available", lambda: False)

    played: list[tuple[Any, Any]] = []
    section = vs.VhubSection()
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        section.player_bridge,
        "play_stream",
        lambda item, stream, **_kw: (played.append((item, stream)), True)[1],
    )

    try:
        section.resize(960, 640)
        section.show()
        section._select_source("site_a", force_reload=False)
        assert section.current_source_key == "site_a"

        # Switch to 全源 mode and search.
        section.search_scope_btn.setChecked(True)
        assert section.search_scope_btn.text() == "全源"
        section.search_edit.setText("并发检索")
        section._on_search()

        assert _wait_until(
            qapp,
            lambda: section._fed_worker is None and section._catalog_req_id == "",
            timeout_s=5.0,
        )

        # Concurrency & Lite filtering checks.
        assert len(ad_a.fetch_calls) == 1 and ad_a.fetch_calls[0]["query"] == "并发检索"
        assert len(ad_b.fetch_calls) == 1 and ad_b.fetch_calls[0]["query"] == "并发检索"
        assert ad_dyn.fetch_calls == [], "Non-Lite WebEngine adapter must be skipped when WebEngine is unavailable"

        # Deduplication: 2 items from site_a + 2 from site_b with 1 overlapping URL -> 3 unique items.
        items = section.card_model.items()
        assert len(items) == 3
        urls = [it.url for it in items]
        assert "https://fixture-a.example/v/101" in urls
        assert "https://fixture-b.example/v/202" in urls
        assert sum("shared-cdn.example/v/dup" in u.lower() for u in urls) == 1

        # Site badges tagged for every card in federated results.
        for it in items:
            lbl = section._card_site_label(it)
            expected = "源甲" if it.site_key == "site_a" else "源乙"
            assert lbl == expected

        # Clicking a cross-site card (site_b while current_source_key == site_a) resolves via site_b's adapter!
        b_row = next(i for i, it in enumerate(items) if it.site_key == "site_b" and it.video_id == "b-202")
        spy_adapters: list[Any] = []
        orig_resolve_async = section.stream_resolver.resolve_async

        def _spy_resolve_async(item, *, adapter=None, **kw):
            spy_adapters.append(adapter)
            return orig_resolve_async(item, adapter=adapter, **kw)

        monkeypatch.setattr(section.stream_resolver, "resolve_async", _spy_resolve_async)

        section._on_card_clicked(section.card_model.index(b_row, 0))
        assert _wait_until(qapp, lambda: len(played) == 1, timeout_s=5.0)
        assert spy_adapters == [ad_b]
        assert ad_b.resolve_calls == ["https://fixture-b.example/v/202"]
        assert ad_a.resolve_calls == []
        assert played[0][0].site_key == "site_b"
        assert played[0][1].url.startswith("https://fixture-b.example/streams/b-202/")
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 5. SiteHealthTracker failover & latency pill


def test_site_health_tracker_auto_failover_and_live_latency_pill(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failing/slow mirrors deprioritize cleanly, fetch_catalog fails over, and VhubSourceBar shows live ms pill."""
    from cozone.core.vhub_models import VhubCatalogPage, VhubCategory, VhubSiteAdapter, VhubVideoItem
    from cozone.core.vhub_registry import SiteHealthTracker, health_tracker
    from cozone.gui.studio import vhub_section as vs

    # 1. Pure SiteHealthTracker ordering semantics.
    tr = SiteHealthTracker()
    m1 = "https://m1.fixture.example"
    m2 = "https://m2.fixture.example"
    m3 = "https://m3.fixture.example"
    assert tr.ordered_mirrors("site_x", (m1, m2, m3)) == [m1, m2, m3]

    tr.record_failure("site_x", m1, "timeout")
    assert tr.failure_count("site_x", m1) == 1
    assert tr.is_in_cooldown("site_x", m1) is False
    assert tr.ordered_mirrors("site_x", (m1, m2, m3))[-1] == m1

    tr.record_failure("site_x", m1, "timeout")
    assert tr.is_in_cooldown("site_x", m1) is True

    tr.record_success("site_x", m2, 850)
    tr.record_success("site_x", m3, 45)
    assert tr.ordered_mirrors("site_x", (m1, m2, m3)) == [m3, m2, m1]
    assert tr.latency_ms("site_x") == 45

    # 2. VhubSiteAdapter.fetch_catalog() auto-failover + latency recording + VhubSourceBar pill update.
    class _FailoverAdapter(VhubSiteAdapter):
        key = "site_failover"
        title = "容灾源"
        mirrors = ("https://m1.fixture.example", "https://m2.fixture.example")
        requires_webengine_catalog = False
        requires_webengine_stream = False

        def __init__(self) -> None:
            self.attempted_urls: list[str] = []

        def categories(self) -> list[VhubCategory]:
            return [VhubCategory("all", "最新")]

        def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
            return f"{(base or self.active_base).rstrip('/')}/cat/{category or 'all'}?p={page}"

        def _http_get_text(self, url: str, **_kw) -> tuple[str, str]:
            self.attempted_urls.append(url)
            if url.startswith("https://m1.fixture.example"):
                raise ConnectionError("primary mirror unreachable")
            time.sleep(0.015)
            return ("<html><body>ok</body></html>", url)

        def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
            _ = html
            return VhubCatalogPage(
                site_key=self.key,
                items=(
                    VhubVideoItem(
                        site_key=self.key,
                        video_id="fo-1",
                        title="容灾测试影片",
                        url=f"{base_url.rstrip('/')}/v/fo-1",
                        cover_url="https://m2.fixture.example/c/fo-1.jpg",
                        duration="11:11",
                    ),
                ),
                page=page,
                has_next=False,
                categories=tuple(self.categories()),
            )

    fo_adapter = _FailoverAdapter()
    _install_fake_vhub_registry(monkeypatch, [fo_adapter])
    monkeypatch.setattr(vs, "webengine_available", lambda: False)

    # First fetch_catalog fails on m1 and automatically fails over to m2.
    page1 = fo_adapter.fetch_catalog(category="all", page=1)
    assert len(page1.items) == 1
    assert fo_adapter.attempted_urls == [
        "https://m1.fixture.example/cat/all?p=1",
        "https://m2.fixture.example/cat/all?p=1",
    ]
    tracker = health_tracker()
    assert tracker.failure_count("site_failover", "https://m1.fixture.example") == 1
    lat_ms = tracker.latency_ms("site_failover")
    assert lat_ms is not None and lat_ms >= 1
    assert tracker.ordered_mirrors("site_failover", fo_adapter.mirrors)[0] == "https://m2.fixture.example"

    # Second fetch_catalog goes straight to healthy m2 without touching failed m1.
    fo_adapter.attempted_urls.clear()
    page2 = fo_adapter.fetch_catalog(category="all", page=2)
    assert page2.page == 2
    assert fo_adapter.attempted_urls == ["https://m2.fixture.example/cat/all?p=2"]

    # Reset tracker and verify VhubSection full async load updates VhubSourceBar latency pill!
    tracker.reset()
    fo_adapter.attempted_urls.clear()
    section = vs.VhubSection()
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    try:
        section.resize(900, 600)
        section.show()
        section._select_source("site_failover", force_reload=True)
        assert _wait_until(
            qapp,
            lambda: section._catalog_req_id == "" and section.card_model.rowCount() == 1,
            timeout_s=5.0,
        )
        assert fo_adapter.attempted_urls == [
            "https://m1.fixture.example/cat/all?p=1",
            "https://m2.fixture.example/cat/all?p=1",
        ]
        pill_btn = section.source_bar.button_for("site_failover")
        assert pill_btn is not None
        assert pill_btn._latency_ok is True
        assert pill_btn._latency_ms is not None and pill_btn._latency_ms >= 1
        assert pill_btn._latency_text() == f"{pill_btn._latency_ms}ms"
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)

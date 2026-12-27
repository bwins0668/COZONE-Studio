"""COZONE v0.96.0 portal theater UX, playback arbiter, detail/stream cache & player interaction gate tests.

Strictly 100% offline: all filesystem/env state is isolated under ``tmp_path``,
zero public network requests are ever issued, and zero sensitive strings touch disk.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QListWidget, QPushButton, QWidget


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
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate APPDATA/LOCALAPPDATA/USERPROFILE/TEMP and app_dir() under tmp_path."""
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

    from cozone.core import db_credentials, settings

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
    return app_root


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
        self.dur = 7_200_000
        self.rate = 1.0
        self.stop_calls = 0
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


def _stub_isolated_play_episode(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Patch _IsolatedCinemaPlayer.play_episode to avoid real FFmpeg/network."""
    from cozone.gui.studio.javdb_player_host import _IsolatedCinemaPlayer

    calls: list[dict] = []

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


def _cinema_item(n: int = 1, title: str = "测试影片"):
    from cozone.core.cinema_models import CinemaItem

    return CinemaItem(
        key=f"k{n}",
        title=f"ABC-{n:03d} {title}",
        source_id="javdb",
        source_name="JavDB",
        vod_id=f"id{n}",
        remarks=f"ABC-{n:03d} · 120 分钟",
    )


def _cand(n: int = 1, quality: str = "1080p"):
    from cozone.core.javdb_models import JavdbStreamCandidate

    return JavdbStreamCandidate(
        url=f"https://cdn.example.invalid/s{n}/index.m3u8",
        label=f"线路 {n}",
        kind="full",
        quality=quality,
    )


def _vhub_item(idx: int = 1):
    from cozone.core.vhub_models import VhubVideoItem

    return VhubVideoItem(
        site_key="missav",
        video_id=f"vid-{idx}",
        title=f"ABC-{idx:03d} 聚合测试影片 {idx}",
        url=f"https://missav.invalid/video-{idx}",
        cover_url=f"https://cdn.example.invalid/cover-{idx}.jpg",
        duration="01:12:00",
        badge="中文字幕",
        code=f"ABC-{idx:03d}",
    )


def _vhub_stream(idx: int = 1, subtitles=()):
    from cozone.core.vhub_models import VhubStreamResult

    return VhubStreamResult(
        url=f"https://cdn.example.invalid/vhub-{idx}/playlist.m3u8",
        headers={"User-Agent": "COZONE-Test/1.0", "Referer": f"https://missav.invalid/video-{idx}"},
        is_hls=True,
        subtitles=tuple(subtitles),
    )


class _FakeStudio(QWidget):
    """Minimal central-surface host for DbPortalOverlay."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._central = QWidget(self)
        self.resize(1280, 820)
        self._central.resize(1280, 820)


# ------------------------------------------------------------------ 1. Global portal playback arbiter


def test_global_portal_playback_arbiter_single_active_player(qapp: QApplication, monkeypatch: pytest.MonkeyPatch):
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow
    from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge

    _stub_isolated_play_episode(monkeypatch)
    javdb_win = JavdbPlayerWindow(lambda: None)
    bridge = VhubPlayerBridge(proxy_getter=lambda: None)
    try:
        # 1. Start JavDB standalone playback.
        assert javdb_win.play(_cinema_item(1), [_cand(1)], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert javdb_win.isVisible() is True
        assert javdb_win._item is not None

        # 2. Starting Vhub playback automatically stops & closes JavdbPlayerWindow.
        assert bridge.play_stream(_vhub_item(1), _vhub_stream(1)) is True
        qapp.processEvents()
        vhub_win = bridge.player_window
        assert vhub_win is not None
        assert vhub_win.isVisible() is True
        assert javdb_win.isVisible() is False
        assert javdb_win._item is None
        assert sum(w.isVisible() for w in (javdb_win, vhub_win)) == 1

        # 3. Vice versa: playing again in JavdbPlayerWindow stops & closes VhubPlayerBridge's window.
        assert javdb_win.play(_cinema_item(2), [_cand(2)], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert javdb_win.isVisible() is True
        assert vhub_win.isVisible() is False
        assert vhub_win._item is None
        assert sum(w.isVisible() for w in (javdb_win, vhub_win)) == 1
    finally:
        bridge.shutdown()
        javdb_win.shutdown()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 2. In-portal split theater dock toggle


def test_portal_split_theater_dock_undock_and_shutdown(qapp: QApplication, monkeypatch: pytest.MonkeyPatch):
    from cozone.gui.studio import db_portal
    from cozone.gui.studio.db_section import DbSectionPage, DbSectionProvider, register_db_section, reset_db_sections
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow

    _stub_isolated_play_episode(monkeypatch)
    reset_db_sections()
    register_db_section(DbSectionProvider(key="stub", title="STUB", order=1, factory=lambda _p: DbSectionPage()))

    studio = _FakeStudio()
    studio.show()
    portal = db_portal.open_portal(studio)
    win = JavdbPlayerWindow(lambda: None, parent_window=studio)
    try:
        qapp.processEvents()
        assert portal.isVisible() is True
        assert portal.theater_stage.isHidden() is True

        assert win.play(_cinema_item(1), [_cand(1)], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        mp = win.player._mp
        assert isinstance(mp, _FakeMp)
        mp.setPosition(42_500)
        stop_before = mp.stop_calls

        dock_btn = win.findChild(QPushButton, "dbPlayerDockToggle")
        ontop_btn = win.findChild(QPushButton, "dbPlayerOnTop")
        assert dock_btn is not None and not dock_btn.isHidden()
        assert ontop_btn is not None
        assert win.is_docked_in_portal is False
        assert win.isWindow() is True

        # Click dock toggle -> docks into portal.theater_stage without stopping playback.
        QTest.mouseClick(dock_btn, Qt.LeftButton)
        qapp.processEvents()
        assert win.is_docked_in_portal is True
        assert win.isWindow() is False
        assert win.parentWidget() is portal.theater_stage
        assert portal.theater_stage.isVisible() is True
        assert portal.docked_player is win
        assert ontop_btn.isHidden() is True
        assert dock_btn.text() == "弹出窗口"
        assert win.player.current_position_ms() == 42_500
        assert mp.stop_calls == stop_before

        # Click dock toggle again -> undocks cleanly back to standalone top-level window.
        QTest.mouseClick(dock_btn, Qt.LeftButton)
        qapp.processEvents()
        assert win.isWindow() is True
        assert win.is_docked_in_portal is False
        assert portal.theater_stage.isHidden() is True
        assert portal.docked_player is None
        assert dock_btn.text() == "嵌入门户"
        assert ontop_btn.isHidden() is False
        assert win.player.current_position_ms() == 42_500
        assert mp.stop_calls == stop_before

        # Re-dock then invoke portal.shutdown() -> cleanly closes docked playback.
        QTest.mouseClick(dock_btn, Qt.LeftButton)
        qapp.processEvents()
        assert win.is_docked_in_portal is True
        portal.shutdown()
        qapp.processEvents()

        assert win.is_docked_in_portal is False
        assert win.isVisible() is False
        assert win._item is None
        assert portal.docked_player is None
        assert mp.stop_calls > stop_before
    finally:
        win.shutdown()
        db_portal.close_portal(studio)
        studio.close()
        studio.deleteLater()
        reset_db_sections()
        db_portal.register_default_db_sections()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 3. Standalone header, fs_drawer_btn & Vhub panel collapse


def test_player_chrome_declutter_and_vhub_single_item_panel_collapse(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.gui.studio.javdb_player_host import JavdbPlayerHost
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow
    from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge

    _stub_isolated_play_episode(monkeypatch)
    host = JavdbPlayerHost(lambda: None, standalone=True)
    win = JavdbPlayerWindow(lambda: None)
    bridge = VhubPlayerBridge(proxy_getter=lambda: None)
    try:
        # JavdbPlayerHost(standalone=True) permanently hides _theater_header across fullscreen toggles.
        host.show()
        qapp.processEvents()
        assert host._theater_header.isHidden() is True
        host.player.toggle_fullscreen()
        qapp.processEvents()
        assert host._theater_header.isHidden() is True
        host.player.exit_fullscreen()
        qapp.processEvents()
        assert host._theater_header.isHidden() is True

        # JavdbPlayerWindow hides player.fs_drawer_btn outside fullscreen, shows it only in fullscreen.
        assert win.play(_cinema_item(1), [_cand(1)], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win.player.fs_drawer_btn.isHidden() is True
        win.player.toggle_fullscreen()
        qapp.processEvents()
        assert win.player.fs_drawer_btn.isHidden() is False
        win.player.exit_fullscreen()
        qapp.processEvents()
        assert win.player.fs_drawer_btn.isHidden() is True

        # VhubPlayerBridge collapses right side panel on single-item open (100% video width).
        assert bridge.play_stream(_vhub_item(1), _vhub_stream(1)) is True
        qapp.processEvents()
        vwin = bridge.player_window
        assert vwin is not None
        assert vwin._panel_wanted is False
        assert vwin.panel_shown is False
    finally:
        bridge.shutdown()
        win.shutdown()
        host.shutdown()
        host.close()
        host.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 4. JavDB single movie_detail cache reuse & clear


def test_javdb_detail_cache_reuses_loaded_detail_and_clears_on_logout_shutdown(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.gui.studio import db_portal, javdb_workspace

    class _FakeCredStore:
        def load_credentials(self):
            return None

        def save_credentials(self, *_args, **_kwargs):
            pass

        def forget(self):
            pass

    class _CountingApiClient:
        def __init__(self) -> None:
            self.detail_calls: list[str] = []
            self.play_calls: list[tuple[str, str]] = []
            self.token = ""
            self.device_uuid = ""
            self.closed = False

        def is_closed(self) -> bool:
            return self.closed

        def set_proxy_getter(self, *_args):
            pass

        def set_token(self, token: str) -> None:
            self.token = str(token or "")

        def set_device_uuid(self, uuid: str) -> None:
            self.device_uuid = str(uuid or "")

        def clear_token(self) -> None:
            self.token = ""

        def close(self) -> None:
            self.closed = True

        def latest_movies(self, **_kwargs):
            return {
                "current_page": 1,
                "movies": [
                    {"id": "mv001", "number": "ABC-101", "title": "Sample 1", "duration": 90},
                ],
            }

        def movie_detail(self, movie_id: str, **_kwargs):
            self.detail_calls.append(str(movie_id))
            return {
                "id": movie_id,
                "number": "ABC-101",
                "title": "Sample 1",
                "duration": 90,
                "play_sources": [{"id": "src-main"}],
                "preview_video_url": "https://cdn.example.invalid/preview.mp4",
            }

        def movie_reviews(self, *_args, **_kwargs):
            return []

        def movie_magnets(self, *_args, **_kwargs):
            return []

        def related_lists(self, *_args, **_kwargs):
            return []

        def play(self, movie_id: str, source_id: str = "", **_kwargs):
            self.play_calls.append((str(movie_id), str(source_id)))
            return {"url": "https://cdn.example.invalid/full/index.m3u8"}

    _stub_isolated_play_episode(monkeypatch)
    stub = _CountingApiClient()
    monkeypatch.setattr(javdb_workspace, "JavdbApiClient", lambda proxy_getter=None: stub)
    monkeypatch.setattr(javdb_workspace, "JavdbCredentialStore", lambda: _FakeCredStore())
    monkeypatch.setattr(javdb_workspace._JavdbWorkspaceController, "_fetch_poster_bytes", lambda self, _url: b"")

    # v1.1.3：默认表封存了 JavDB 板块；该用例专门覆盖详情缓存，测试内自行启封注册
    from cozone.gui.studio.db_section import (
        DbSectionProvider,
        register_db_section,
        reset_db_sections,
    )

    reset_db_sections()
    db_portal.register_default_db_sections()
    register_db_section(
        DbSectionProvider(
            key="javdb",
            title="JavDB",
            icon="film",
            order=10,
            enabled=True,
            factory=lambda portal: javdb_workspace._mount_javdb_section(portal),
        )
    )
    studio = _FakeStudio()
    studio.show()
    db_portal.open_portal(studio)
    try:
        qapp.processEvents()
        pages = studio.findChildren(QWidget, "dbJavdbSection")
        assert pages, "JavdbSectionPage did not mount"
        page = pages[0]
        ctrl = page._controller
        # Mark authenticated in-memory so Play resolves full stream via _make_api_detail_work.
        ctrl.session_store.set_api_auth("tok-cache-1", device_uuid="dev-1", account_hint="tester")
        stub.set_token("tok-cache-1")

        # Open detail view -> loads movie_detail once and populates _detail_cache via detail_loaded signal.
        page._open_detail_view("mv001", item=_cinema_item(101))
        assert _wait_until(
            qapp,
            lambda: page._detail_page is not None and page._detail_page.state == "content",
            timeout_s=5.0,
        )
        assert stub.detail_calls == ["mv001"]
        assert "mv001" in ctrl._detail_cache

        # Click Play -> reuses cached MovieDetail without a second movie_detail call.
        play_btn = page._detail_page.findChild(QPushButton, "dbDetailPlayBtn")
        assert play_btn is not None
        play_btn.click()
        assert _wait_until(qapp, lambda: len(stub.play_calls) >= 1 and ctrl.player_window.isVisible(), timeout_s=5.0)
        assert stub.detail_calls == ["mv001"], f"Expected single movie_detail call, got {stub.detail_calls}"

        # Logout clears detail cache.
        ctrl._on_logout_requested()
        qapp.processEvents()
        assert len(ctrl._detail_cache) == 0

        # Shutdown also clears detail cache.
        ctrl._cache_detail_payload("mv001", {"id": "mv001", "number": "ABC-101"})
        assert "mv001" in ctrl._detail_cache
        ctrl.shutdown()
        assert len(ctrl._detail_cache) == 0
    finally:
        db_portal.close_portal(studio)
        studio.close()
        studio.deleteLater()
        reset_db_sections()
        db_portal.register_default_db_sections()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 5. _IsolatedCinemaPlayer benign UI prefs only


def test_isolated_cinema_player_persists_only_benign_numeric_ui_prefs(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.gui.studio.javdb_player_host import JavdbPlayerHost, _ui_state_path

    _stub_isolated_play_episode(monkeypatch)
    secret_title = "TOPSECRET_TITLE_DO_NOT_WRITE"
    secret_code = "SECRET-999"
    secret_url = "https://secret-origin.invalid/private-token-777/index.m3u8"

    host1 = JavdbPlayerHost(lambda: None, standalone=True)
    try:
        from cozone.core.cinema_models import CinemaItem
        from cozone.core.javdb_models import JavdbStreamCandidate

        it = CinemaItem(
            key="secret-key",
            title=f"{secret_code} {secret_title}",
            source_id="javdb",
            source_name="JavDB",
            vod_id=secret_code,
            remarks=secret_code,
        )
        c = JavdbStreamCandidate(url=secret_url, label="线路 1", kind="full", quality="1080p")
        host1.play_candidate(it, c)

        pl = host1.player
        pl.vol_slider.setValue(64)
        pl.mute_btn.setChecked(True)
        pl._on_mute_toggled(True)
        pl._set_aspect_idx(1)  # "fill"
        pl._rate_idx = 4       # 1.5x
        pl.rate_btn.setText("1.5x")
        pl._emit_prefs()
        host1.shutdown()
    finally:
        host1.close()
        host1.deleteLater()
        _flush_qt(qapp)

    ini_path = _ui_state_path()
    assert ini_path.is_file()
    raw_ini = ini_path.read_text(encoding="utf-8", errors="replace")
    assert "[db_player_ui]" in raw_ini
    for forbidden in (secret_title, secret_code, secret_url, "secret-origin.invalid", "private-token-777", "https://"):
        assert forbidden not in raw_ini

    st = QSettings(str(ini_path), QSettings.IniFormat)
    st.beginGroup("db_player_ui")
    keys = set(st.childKeys())
    st.endGroup()
    assert keys == {"volume", "muted", "aspect_mode", "playback_rate"}

    # Ensure no cinema_player_prefs.json leaked alongside ui_state.ini.
    assert not (ini_path.parent / "cinema_player_prefs.json").exists()

    # A newly constructed _IsolatedCinemaPlayer restores the benign numeric/enum prefs.
    host2 = JavdbPlayerHost(lambda: None, standalone=True)
    try:
        pl2 = host2.player
        assert pl2.vol_slider.value() == 64
        assert pl2.mute_btn.isChecked() is True
        assert pl2._ASPECTS[pl2._aspect_idx][0] == "fill"
        assert pl2._RATES[pl2._rate_idx] == pytest.approx(1.5)
    finally:
        host2.shutdown()
        host2.close()
        host2.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 6. Vhub multi-subtitles + LRU stream cache


def test_vhub_multi_subtitle_auto_zh_and_section_stream_lru_cache(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core.cinema_subtitles import SubtitleCue, SubtitleTrack
    from cozone.core.vhub_models import VhubSubtitleTrack
    from cozone.gui.studio import vhub_browser as vb
    from cozone.gui.studio import vhub_section as vs
    from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge

    _stub_isolated_play_episode(monkeypatch)
    monkeypatch.setattr(vs, "webengine_available", lambda: False)
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)

    # A. VhubPlayerBridge registers ALL stream.subtitles and auto-selects the Chinese track.
    fetched_urls: list[str] = []

    def _fake_sub_fetcher(url: str, *, source_name: str = "", proxy: str | None = None) -> SubtitleTrack:
        fetched_urls.append(url)
        return SubtitleTrack([SubtitleCue(0, 5000, f"cue:{source_name}")], source_name=source_name)

    bridge = VhubPlayerBridge(proxy_getter=lambda: None)
    bridge._subtitle_fetcher = _fake_sub_fetcher
    try:
        subs = (
            VhubSubtitleTrack(lang="en", label="English", url="https://cdn.example.invalid/sub-en.vtt"),
            VhubSubtitleTrack(lang="zh-CN", label="简体中文", url="https://cdn.example.invalid/sub-zh.vtt"),
            VhubSubtitleTrack(lang="ja", label="日本語", url="https://cdn.example.invalid/sub-ja.vtt"),
        )
        assert bridge.play_stream(_vhub_item(1), _vhub_stream(1, subtitles=subs)) is True
        win = bridge.player_window
        assert win is not None
        player = win.player

        assert len(player.external_subtitles) == 3
        assert [t[0] for t in player.external_subtitles] == ["en", "zh-CN", "ja"]
        assert _wait_until(qapp, lambda: player.active_external_subtitle_index == 1 and player._sub_track is not None)
        assert player.active_external_subtitle_index == 1
        assert fetched_urls == ["https://cdn.example.invalid/sub-zh.vtt"]
    finally:
        bridge.shutdown()
        _flush_qt(qapp)

    # B. VhubSection in-memory LRU stream cache serves repeat clicks instantaneously & clears on shutdown().
    class _StubLoader(QObject):
        loaded = Signal(str, object)
        challenge_required = Signal(str, str, str)
        failed = Signal(str, str)

        def fetch_async(self, *_args, **_kwargs) -> str:
            return "cat-1"

        def cancel(self, *_args, **_kwargs) -> None:
            pass

        def shutdown(self) -> None:
            pass

    class _StubResolver(QObject):
        resolved = Signal(str, object)
        challenge_required = Signal(str, str, str)
        failed = Signal(str, str)

        def __init__(self) -> None:
            super().__init__()
            self.resolve_calls: list[str] = []

        def resolve_async(self, item, **_kwargs) -> str:
            req_id = f"sreq-{len(self.resolve_calls) + 1}"
            self.resolve_calls.append(item.url)
            return req_id

        def cancel(self, *_args, **_kwargs) -> None:
            pass

        def shutdown(self) -> None:
            pass

    resolver = _StubResolver()
    section = vs.VhubSection(catalog_loader=_StubLoader(), stream_resolver=resolver)
    play_calls: list[tuple] = []
    monkeypatch.setattr(
        section.player_bridge,
        "play_stream",
        lambda it, st, queue=(): (play_calls.append((it.url, st.url)) or True),
    )
    try:
        item = _vhub_item(7)
        stream = _vhub_stream(7)
        section.card_model.set_items([item])

        # First click triggers resolve_async; resolution populates _stream_cache.
        section._resolve_and_play(item)
        assert len(resolver.resolve_calls) == 1
        req_id = section._stream_req_id
        assert req_id == "sreq-1"
        section._on_stream_resolved(req_id, stream)
        assert len(play_calls) == 1
        assert len(section._stream_cache) == 1

        # Second click hits LRU stream cache instantaneously with zero extra resolve_async calls.
        section._resolve_and_play(item)
        assert len(resolver.resolve_calls) == 1
        assert len(play_calls) == 2
        assert section._stream_req_id == ""

        # shutdown() clears the in-memory stream cache.
        section.shutdown()
        assert len(section._stream_cache) == 0
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 7. CinemaPlayerWidget gestures & async subtitle dialog


def test_cinema_player_zero_delay_click_wheel_osd_right_hold_and_async_subtitles(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core.cinema_subtitles import OnlineSubtitleHit, SubtitleCue, SubtitleTrack
    from cozone.core.settings import Settings
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio.engine_host import StudioHost

    host = StudioHost(Settings(out_dir=str(tmp_path / "downloads")))
    player = cp_mod.CinemaPlayerWidget(host)
    try:
        # 0ms click play/pause: legacy 210ms _click_timer is completely gone.
        assert not hasattr(player, "_click_timer")

        fake_mp = _FakeMp(player)
        player._mp = fake_mp
        player._dur_ms = fake_mp.dur
        vw = QWidget(player._stage_stack)
        vw.resize(640, 360)
        vw.installEventFilter(player)
        player._stage_stack.addWidget(vw)
        player._stage_stack.setCurrentWidget(vw)
        player._video_widget = vw
        player.resize(720, 460)
        player.show()
        qapp.processEvents()

        # Left-click toggles play -> pause cleanly after v1.4.0 180ms dblclick-debounce window.
        assert player.is_playing() is True
        pt = QPointF(100.0, 100.0)
        QApplication.sendEvent(
            vw, QMouseEvent(QEvent.MouseButtonPress, pt, pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        )
        QApplication.sendEvent(
            vw, QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
        )
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline and player.is_playing():
            qapp.processEvents()
            time.sleep(0.02)
        assert player.is_playing() is False

        # Second click toggles pause -> play after 180ms debounce window.
        QApplication.sendEvent(
            vw, QMouseEvent(QEvent.MouseButtonPress, pt, pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        )
        QApplication.sendEvent(
            vw, QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
        )
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline and not player.is_playing():
            qapp.processEvents()
            time.sleep(0.02)
        assert player.is_playing() is True

        # Wheel ±5% volume OSD (auto-unmuting on upward scroll).
        player.vol_slider.setValue(50)
        player.mute_btn.setChecked(True)
        QApplication.sendEvent(
            vw,
            QWheelEvent(
                pt, pt, QPoint(0, 0), QPoint(0, 120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False
            ),
        )
        assert player.vol_slider.value() == 55
        assert player.mute_btn.isChecked() is False
        assert player._last_osd_text == "音量 55%"

        QApplication.sendEvent(
            vw,
            QWheelEvent(
                pt, pt, QPoint(0, 0), QPoint(0, -120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False
            ),
        )
        assert player.vol_slider.value() == 50
        assert player._last_osd_text == "音量 50%"

        # Right-arrow hold (>=280ms v1.4.0 threshold) -> 2.5x boost; release -> restore prior 1x rate.
        player._rate_idx = 2  # 1.0x
        fake_mp.setPlaybackRate(1.0)
        QApplication.sendEvent(vw, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        time.sleep(0.30)
        qapp.processEvents()
        QApplication.sendEvent(vw, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", True))
        assert player._temp_boost_active is True
        assert fake_mp.rate == pytest.approx(2.5)
        assert "2.5x" in player._last_osd_text

        QApplication.sendEvent(vw, QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", False))
        assert player._temp_boost_active is False
        assert fake_mp.rate == pytest.approx(1.0)
        assert "恢复 1x" in player._last_osd_text

        # Async _open_subtitle_dialog runs online search & download off the GUI thread without blocking.
        main_tid = threading.get_ident()
        search_tids: list[int] = []
        dl_tids: list[int] = []
        search_gate = threading.Event()
        search_btn_disabled_midflight: list[bool] = []

        def _fake_search(query: str, *, proxy: str | None = None):
            search_tids.append(threading.get_ident())
            search_gate.wait(timeout=2.0)
            return [
                OnlineSubtitleHit(
                    title=f"{query}.zh.srt",
                    language="zh",
                    format="srt",
                    download_url="https://cdn.example.invalid/demo.srt",
                )
            ]

        def _fake_download(url: str, *, fmt: str = "srt", source_name: str = "", proxy: str | None = None):
            dl_tids.append(threading.get_ident())
            return SubtitleTrack([SubtitleCue(0, 4000, "异步字幕成功")], source_name=source_name)

        monkeypatch.setattr(cp_mod, "search_online_subtitles", _fake_search)
        monkeypatch.setattr(cp_mod, "download_online_subtitle", _fake_download)

        dialog_errors: list[str] = []

        def _drive_subtitle_dialog() -> None:
            dlg = QApplication.activeModalWidget()
            if not isinstance(dlg, QDialog):
                QTimer.singleShot(20, _drive_subtitle_dialog)
                return
            try:
                q_edit = dlg.findChild(QLineEdit)
                hit_list = dlg.findChild(QListWidget)
                buttons = {b.text(): b for b in dlg.findChildren(QPushButton)}
                search_btn = buttons["搜索在线字幕"]
                mount_btn = buttons["挂载选中字幕"]
                assert q_edit is not None and hit_list is not None

                q_edit.setText("demo-movie")
                search_btn.click()
                # Search runs asynchronously: GUI stays responsive and search_btn is disabled while active.
                assert _wait_until(qapp, lambda: len(search_tids) == 1, timeout_s=3.0)
                search_btn_disabled_midflight.append(not search_btn.isEnabled())
                search_gate.set()

                assert _wait_until(qapp, lambda: hit_list.count() == 1 and search_btn.isEnabled(), timeout_s=3.0)
                hit_list.setCurrentRow(0)
                mount_btn.click()
            except Exception as exc:  # noqa: BLE001
                dialog_errors.append(f"{type(exc).__name__}: {exc}")
                search_gate.set()
                dlg.reject()

        QTimer.singleShot(25, _drive_subtitle_dialog)
        player._open_subtitle_dialog()

        assert dialog_errors == []
        assert search_btn_disabled_midflight == [True]
        assert len(search_tids) == 1 and search_tids[0] != main_tid
        assert len(dl_tids) == 1 and dl_tids[0] != main_tid
        assert player._sub_track is not None
        assert player._sub_track.source_name == "demo-movie.zh.srt"
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        host.shutdown()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 8. ComicReader fullscreen top-edge hover


def test_comic_reader_fullscreen_top_edge_hover_reveal_and_hide(qapp: QApplication):
    from cozone.gui.studio.comic_reader import ComicReader

    reader = ComicReader()
    try:
        reader.resize(800, 600)
        reader.show()
        qapp.processEvents()

        assert reader.bar.isVisible() is True
        reader.set_fullscreen(True)
        qapp.processEvents()
        assert reader.bar.isHidden() is True
        assert reader.full.text() == "退出全屏"

        vp = reader.canvas.viewport()

        def _move_to_reader_y(y: int) -> None:
            local_in_vp = vp.mapFrom(reader, QPoint(200, y))
            pt = QPointF(float(local_in_vp.x()), float(local_in_vp.y()))
            ev = QMouseEvent(QEvent.MouseMove, pt, pt, Qt.NoButton, Qt.NoButton, Qt.NoModifier)
            QApplication.sendEvent(vp, ev)
            qapp.processEvents()

        # Hover within top edge (<= 36px) reveals bar.
        _move_to_reader_y(20)
        assert reader.bar.isVisible() is True

        # Moving within hysteresis band (37..56px) keeps bar visible.
        _move_to_reader_y(45)
        assert reader.bar.isVisible() is True

        # Moving below 56px hides bar again.
        _move_to_reader_y(120)
        assert reader.bar.isHidden() is True

        # Boundary check on canvas.viewport(): exactly 36px reveals, 57px hides (even under Studio QSS).
        _move_to_reader_y(36)
        assert reader.bar.isVisible() is True

        _move_to_reader_y(57)
        assert reader.bar.isHidden() is True

        reader.set_fullscreen(False)
        qapp.processEvents()
        assert reader.bar.isVisible() is True
        assert reader.full.text() == "全屏"
    finally:
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)

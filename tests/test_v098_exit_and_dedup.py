"""COZONE v0.98.0 Wave-2 offline gate suite: exit/back guards, zero zombie popup & template/search dedup.

Strictly 100% offline: zero public network requests, all env/app_dir isolated under ``tmp_path``,
synthetic fixture keys/URLs only, and deterministic teardown with ``reset_media_focus_for_tests()``.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Qt, QUrl, Signal
from PySide6.QtGui import QKeySequence, QMouseEvent
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QVBoxLayout, QWidget

_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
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
        "cozone.gui.studio.page_music",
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


def _stub_isolated_play_episode(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Patch _IsolatedCinemaPlayer.play_episode so portal player tests never touch FFmpeg/network."""
    from cozone.gui.studio.javdb_player_host import _IsolatedCinemaPlayer

    calls: list[dict[str, Any]] = []

    def _play_episode(self, item, route, ep, *, resume_ms=0, headers=None, **_kw) -> bool:
        if self._mp is None:
            self._mp = _FakeMp(self)
        self._cur_item = item
        self._cur_route = route
        self._cur_episode = ep
        self._user_paused_or_stopped = False
        self._playback_generation += 1
        self._dur_ms = self._mp.dur
        self._mp.pos = int(resume_ms or 0)
        self._mp.play()
        calls.append({"item": item, "url": ep.url, "resume_ms": resume_ms, "headers": headers})
        self.playback_generation_changed.emit(self._playback_generation)
        return True

    monkeypatch.setattr(_IsolatedCinemaPlayer, "play_episode", _play_episode)
    return calls


def _cinema_item(n: int = 1, *, playable: bool = True, routes_count: int = 2):
    from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute

    routes = tuple(
        PlayRoute(
            name=f"线路{r}",
            source_id=f"src_{r}",
            source_name=f"片源{r}",
            episodes=(
                PlayEpisode(
                    name="第01集",
                    url=f"https://cdn{r}.example.invalid/item{n}/ep1.m3u8",
                    index=0,
                ),
            ),
        )
        for r in range(1, routes_count + 1)
    ) if playable else ()
    return CinemaItem(
        key=f"syn_item_{n}",
        title=f"测试剧集 {n}",
        source_id="src_1",
        source_name="片源1",
        vod_id=f"vod_{n}",
        remarks="全1集",
        routes=routes,
    )


def _cand(n: int = 1):
    from cozone.core.javdb_models import JavdbStreamCandidate

    return JavdbStreamCandidate(
        url=f"https://cdn.example.invalid/s{n}/index.m3u8",
        label=f"线路 {n}",
        kind="full",
        quality="1080p",
    )


def _vhub_item(idx: int = 1, site_key: str = "maccms_shayu"):
    from cozone.core.vhub_models import VhubVideoItem

    return VhubVideoItem(
        site_key=site_key,
        video_id=f"vid-{idx}",
        title=f"SYN-{idx:03d} 聚合测试片 {idx}",
        url=f"https://site.example.invalid/watch/{idx}",
        cover_url=f"https://cdn.example.invalid/cover-{idx}.jpg",
        duration="00:42:00",
        badge="高清",
        code=f"SYN-{idx:03d}",
    )


def _vhub_stream(idx: int = 1):
    from cozone.core.vhub_models import VhubStreamResult

    return VhubStreamResult(
        url=f"https://cdn.example.invalid/vhub-{idx}/playlist.m3u8",
        headers={"User-Agent": "COZONE-Test/1.0"},
        is_hls=True,
    )


class _FakeStudio(QWidget):
    """Minimal central-surface host for DbPortalOverlay."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._central = QWidget(self)
        self.resize(1280, 820)
        self._central.resize(1280, 820)


class _StubSectionPage(QWidget):
    """Minimal portal section page for offline section switching tests."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.enter_count = 0
        self.leave_count = 0
        self.shutdown_count = 0

    def on_enter(self, _params=None) -> None:
        self.enter_count += 1

    def on_leave(self) -> None:
        self.leave_count += 1

    def shutdown(self) -> None:
        self.shutdown_count += 1


def _make_studio_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cozone.core.settings import Settings
    from cozone.gui.studio import page_live as pl_mod
    from cozone.gui.studio import window as window_mod

    orig_live_init = pl_mod.LiveHubPage.__init__

    def _offline_live_init(self, host_obj, parent=None, **kwargs):
        kwargs["auto_probe"] = False
        return orig_live_init(self, host_obj, parent, **kwargs)

    monkeypatch.setattr(pl_mod.LiveHubPage, "__init__", _offline_live_init)
    monkeypatch.setattr(window_mod, "app_dir", lambda: tmp_path / "app")
    opts = Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = False
    opts.health_probe = False
    win = window_mod.StudioWindow(opts)
    if getattr(win, "page_cinema", None) is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    return win


# ------------------------------------------------------------------ 1. JavdbPlayerWindow back btn & Esc


def test_javdb_player_window_back_btn_and_esc_contracts(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.gui.studio import db_portal
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow

    _stub_isolated_play_episode(monkeypatch)
    monkeypatch.setattr(db_portal, "_PORTAL_VEIL_MS", 0)

    studio = _FakeStudio()
    studio.show()
    portal = db_portal.DbPortalOverlay(studio)
    portal.resize(1280, 820)
    portal.show()
    win = JavdbPlayerWindow(lambda: None)
    closed_events: list[int] = []
    win.closed.connect(lambda: closed_events.append(1))
    try:
        # A. Standalone mode: visible dbPlayerBackBtn outside tool_row, privacy-clean.
        assert win.play(_cinema_item(1), [_cand(1)], headers_for=lambda _u: {}) is True
        win.resize(1000, 640)
        qapp.processEvents()

        back_btn = win.findChild(QPushButton, "dbPlayerBackBtn")
        assert back_btn is win.back_btn
        assert back_btn.text() == "← 返回"
        assert back_btn.parent() is win._top_strip
        assert back_btn not in win.tool_row.findChildren(QPushButton)
        assert back_btn.isVisible() is True
        for text_blob in (back_btn.text(), back_btn.toolTip(), back_btn.accessibleName(), win.windowTitle()):
            assert "javdb" not in (text_blob or "").lower()

        # Standalone Esc: 1st Esc dismisses help card; 2nd Esc leaves standalone window open (compat).
        win.help_card.toggle()
        qapp.processEvents()
        assert win.help_card.isVisible() is True
        QTest.keyClick(win, Qt.Key_Escape)
        qapp.processEvents()
        assert win.help_card.isVisible() is False
        assert win.isVisible() is True
        QTest.keyClick(win, Qt.Key_Escape)
        qapp.processEvents()
        assert win.isVisible() is True
        assert closed_events == []

        # Clicking dbPlayerBackBtn in standalone stops playback, hides window, and emits closed.
        mp = win.player._mp
        assert mp is not None
        prev_stops = mp.stop_calls
        back_btn.click()
        qapp.processEvents()
        assert mp.stop_calls > prev_stops
        assert win.isVisible() is False
        assert len(closed_events) == 1

        # B. Docked mode: back_btn remains visible outside tool_row; clicking it stops, undocks & emits closed.
        assert win.play(_cinema_item(2), [_cand(2)], headers_for=lambda _u: {}) is True
        assert win.dock_into_portal(portal) is True
        qapp.processEvents()
        assert win.is_docked_in_portal is True
        assert portal.docked_player is win
        assert back_btn.isVisible() is True
        assert back_btn not in win.tool_row.findChildren(QPushButton)

        prev_stops = mp.stop_calls
        back_btn.click()
        qapp.processEvents()
        assert mp.stop_calls > prev_stops
        assert win.is_docked_in_portal is False
        assert portal.docked_player is None
        assert portal.theater_stage.isVisible() is False
        assert len(closed_events) == 2

        # C. Docked Esc closes & undocks theater cleanly.
        assert win.play(_cinema_item(3), [_cand(3)], headers_for=lambda _u: {}) is True
        assert win.dock_into_portal(portal) is True
        qapp.processEvents()
        assert win.is_docked_in_portal is True
        prev_stops = mp.stop_calls
        QTest.keyClick(win, Qt.Key_Escape)
        qapp.processEvents()
        assert mp.stop_calls > prev_stops
        assert win.is_docked_in_portal is False
        assert portal.docked_player is None
        assert portal.theater_stage.isVisible() is False
        assert len(closed_events) == 3
    finally:
        win.shutdown()
        portal.shutdown()
        studio.close()
        studio.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 2. DbDetailPage back btn & Portal switch


def test_db_detail_page_back_btn_and_portal_section_switch_stops_docked_player(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.gui.studio import db_portal
    from cozone.gui.studio.db_detail_page import DbDetailPage
    from cozone.gui.studio.db_section import DbSectionProvider
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow

    _stub_isolated_play_episode(monkeypatch)
    monkeypatch.setattr(db_portal, "_PORTAL_VEIL_MS", 0)

    # A. DbDetailPage left-aligned dbDetailBackBtn ("← 返回", privacy-clean) closes detail cleanly.
    class _StubDetailClient:
        def movie_detail(self, movie_id: str, cancel_check=None):
            return {
                "movie": {
                    "id": movie_id,
                    "number": "SYN-098",
                    "title": "离线详情测试条目",
                    "duration": 90,
                    "release_date": "2026-01-01",
                    "score": 4.5,
                    "score_count": 10,
                    "magnets": [],
                }
            }

        def movie_reviews(self, *_args, **_kwargs):
            return {"reviews": []}

        def movie_lists(self, *_args, **_kwargs):
            return {"lists": []}

        def related_movies(self, *_args, **_kwargs):
            return {"movies": []}

    detail = DbDetailPage(_StubDetailClient(), "m-098")
    close_hits: list[int] = []
    detail.request_close.connect(lambda: close_hits.append(1))
    detail.resize(1024, 720)
    detail.show()
    qapp.processEvents()
    try:
        assert _wait_until(qapp, lambda: detail.state == "content", timeout_s=3.0)
        back_btn = detail.findChild(QPushButton, "dbDetailBackBtn")
        assert back_btn is not None
        assert back_btn.text() == "← 返回"
        assert back_btn.isVisible() is True
        assert back_btn.geometry().left() < detail._close_btn.geometry().left()
        for blob in (back_btn.text(), back_btn.toolTip(), back_btn.accessibleName()):
            assert "javdb" not in (blob or "").lower()
        back_btn.click()
        qapp.processEvents()
        assert close_hits == [1]
    finally:
        detail.shutdown()
        detail.close()
        detail.deleteLater()
        _flush_qt(qapp)

    # B. DbPortalOverlay switching sections (vhub -> comic) stops & hides docked theater player.
    pages: dict[str, _StubSectionPage] = {}

    def _make_section(key: str):
        def _factory(parent):
            pg = _StubSectionPage(parent)
            pages[key] = pg
            return pg

        return _factory

    providers = {
        "vhub": DbSectionProvider(key="vhub", title="聚合", icon="film", order=1, factory=_make_section("vhub")),
        "comic": DbSectionProvider(key="comic", title="漫画", icon="book", order=2, factory=_make_section("comic")),
    }
    monkeypatch.setattr(db_portal, "get_db_section", lambda k: providers.get(k))
    monkeypatch.setattr(db_portal, "iter_db_sections", lambda: list(providers.values()))

    studio = _FakeStudio()
    studio.show()
    portal = db_portal.DbPortalOverlay(studio)
    portal.resize(1280, 820)
    portal.show()
    win = JavdbPlayerWindow(lambda: None)
    try:
        assert portal.switch_section("vhub") is True
        assert win.play(_cinema_item(9), [_cand(9)], headers_for=lambda _u: {}) is True
        assert win.dock_into_portal(portal) is True
        qapp.processEvents()
        assert portal.docked_player is win
        assert portal.theater_stage.isVisible() is True
        mp = win.player._mp
        assert mp is not None
        prev_stops = mp.stop_calls

        assert portal.switch_section("comic") is True
        qapp.processEvents()
        assert portal.active_section_key() == "comic"
        assert portal.docked_player is None
        assert win.is_docked_in_portal is False
        assert win.isVisible() is False
        assert portal.theater_stage.isVisible() is False
        assert mp.stop_calls > prev_stops
        assert pages["vhub"].leave_count == 1
        assert pages["comic"].enter_count == 1
    finally:
        win.shutdown()
        portal.shutdown()
        studio.close()
        studio.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 3. Zero zombie popup on close & Vhub on_leave


def test_closing_player_cancels_inflight_resolution_and_vhub_on_leave_stops_always(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core.vhub_models import VhubCatalogPage
    from cozone.gui.studio import db_portal, javdb_workspace
    from cozone.gui.studio.vhub_section import VhubSection

    _stub_isolated_play_episode(monkeypatch)
    monkeypatch.setattr(db_portal, "_PORTAL_VEIL_MS", 0)

    # A. VhubSection: closing JavdbPlayerWindow cancels in-flight stream resolution (no late zombie reopen)
    #    AND on_leave() stops playback even when on_top=True or is_docked_in_portal=True.
    cancelled_reqs: list[str] = []

    class _ManualResolver(QObject):
        resolved = Signal(str, object)
        challenge_required = Signal(str, str, str)
        failed = Signal(str, str)

        def __init__(self) -> None:
            super().__init__()
            self._seq = 0

        def resolve_async(self, item, **_kw) -> str:
            self._seq += 1
            return f"req-{self._seq}"

        def cancel(self, req_id: str) -> None:
            cancelled_reqs.append(req_id)

        def shutdown(self) -> None:
            pass

    class _NoopCatalogLoader(QObject):
        loaded = Signal(str, object)
        challenge_required = Signal(str, str, str)
        failed = Signal(str, str)

        def load_async(self, *_args, **_kwargs) -> str:
            return "cat-1"

        def cancel(self, *_args, **_kwargs) -> None:
            pass

        def shutdown(self) -> None:
            pass

    studio = _FakeStudio()
    studio.show()
    portal = db_portal.DbPortalOverlay(studio)
    portal.resize(1280, 820)
    portal.show()
    resolver = _ManualResolver()
    cat_loader = _NoopCatalogLoader()
    section = VhubSection(
        host=None,
        catalog_loader=cat_loader,
        stream_resolver=resolver,
    )
    section.resize(1100, 720)
    section.show()
    qapp.processEvents()
    try:
        item1 = _vhub_item(1)
        item2 = _vhub_item(2)
        section._on_catalog_loaded("cat-1", VhubCatalogPage(site_key="maccms_shayu", page=1, items=(item1, item2)))
        qapp.processEvents()

        # Start playback so player_window is created & visible.
        assert section.player_bridge.play_stream(item1, _vhub_stream(1), queue=[item1, item2]) is True
        pwin = section.player_bridge.player_window
        assert pwin is not None and pwin.isVisible() is True

        # Start in-flight stream resolution for item2, then close player window.
        section._resolve_and_play(item2)
        pending_req = section._stream_req_id
        assert pending_req == "req-1"
        pwin.close()
        qapp.processEvents()
        assert pending_req in cancelled_reqs
        assert section._stream_req_id == ""
        assert pwin.isVisible() is False

        # Late resolution signal MUST NOT reopen player_window!
        resolver.resolved.emit(pending_req, _vhub_stream(2))
        qapp.processEvents()
        assert pwin.isVisible() is False
        assert section.player_bridge.current_item is None

        # VhubSection.on_leave() stops playback even when on_top is True.
        assert section.player_bridge.play_stream(item1, _vhub_stream(1)) is True
        qapp.processEvents()
        pwin.set_on_top(True)
        assert pwin.on_top is True
        assert pwin.isVisible() is True
        mp = pwin.player._mp
        assert mp is not None
        prev_stops = mp.stop_calls
        section.on_leave()
        qapp.processEvents()
        assert pwin.isVisible() is False
        assert mp.stop_calls > prev_stops

        # VhubSection.on_leave() stops playback even when is_docked_in_portal is True.
        assert section.player_bridge.play_stream(item2, _vhub_stream(2)) is True
        assert pwin.dock_into_portal(portal) is True
        qapp.processEvents()
        assert pwin.is_docked_in_portal is True
        prev_stops = mp.stop_calls
        section.on_leave()
        qapp.processEvents()
        assert pwin.is_docked_in_portal is False
        assert pwin.isVisible() is False
        assert mp.stop_calls > prev_stops
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        portal.shutdown()
        studio.close()
        studio.deleteLater()
        _flush_qt(qapp)

    # B. JavdbWorkspaceController: closing JavdbPlayerWindow cancels in-flight _detail_worker so late
    #    resolve never re-opens JavdbPlayerWindow.
    entered = threading.Event()
    release_api = threading.Event()

    class _FakeCredStore:
        def load_credentials(self):
            return None

        def save_credentials(self, *_args, **_kwargs):
            pass

        def forget(self):
            pass

    class _SlowApiClient:
        def __init__(self) -> None:
            self.closed = False

        def is_closed(self) -> bool:
            return self.closed

        def set_proxy_getter(self, *_args):
            pass

        def set_token(self, *_args):
            pass

        def set_device_uuid(self, *_args):
            pass

        def clear_token(self):
            pass

        def close(self) -> None:
            self.closed = True

        def movie_detail(self, movie_id: str, cancel_check=None):
            entered.set()
            release_api.wait(timeout=3.0)
            return {
                "movie": {
                    "id": movie_id,
                    "number": "SYN-777",
                    "title": "延迟到达影片",
                    "preview_video_url": "https://cdn.example.invalid/late-preview.mp4",
                }
            }

    api = _SlowApiClient()
    monkeypatch.setattr(javdb_workspace, "JavdbApiClient", lambda proxy_getter=None: api)
    monkeypatch.setattr(javdb_workspace, "JavdbCredentialStore", lambda: _FakeCredStore())
    monkeypatch.setattr(javdb_workspace._JavdbWorkspaceController, "_fetch_poster_bytes", lambda self, _url: b"")

    host_widget = QWidget()
    host_lay = QVBoxLayout(host_widget)
    ctrl = javdb_workspace._JavdbWorkspaceController(host_widget, host_lay)
    handoff_calls: list[str] = []
    monkeypatch.setattr(
        ctrl,
        "_handoff_stream_to_player",
        lambda url, *_a, **_kw: handoff_calls.append(str(url)),
    )
    try:
        # Open player window once, then launch in-flight detail resolution.
        assert ctrl.player_window.play(_cinema_item(5), [_cand(5)], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert ctrl.player_window.isVisible() is True

        target_item = _cinema_item(6)
        ctrl._resolve_and_play(target_item)
        assert entered.wait(timeout=3.0), "movie_detail worker did not start"
        assert ctrl._detail_worker is not None
        gen_before = ctrl._detail_gen

        # Closing player_window emits closed -> _cancel_detail_play().
        ctrl.player_window.close()
        qapp.processEvents()
        assert ctrl._detail_gen > gen_before
        assert ctrl._detail_worker is None
        assert ctrl.player_window.isVisible() is False

        # Unblock worker and pump events: late result MUST NOT reopen player_window.
        release_api.set()
        time.sleep(0.05)
        _flush_qt(qapp, rounds=6)
        assert handoff_calls == []
        assert ctrl.player_window.isVisible() is False
    finally:
        release_api.set()
        ctrl.shutdown()
        host_widget.close()
        host_widget.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 4. Cinema Back & Esc strict stop


def test_cinema_back_and_esc_stop_playback_and_block_late_callbacks(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cozone.gui.studio import page_cinema as pc_mod
    from cozone.gui.studio.media_focus import active_media_owner

    win = _make_studio_window(tmp_path, monkeypatch)
    win.resize(1280, 820)
    win.show()
    qapp.processEvents()

    try:
        cinema = win.page_cinema
        assert cinema is not None
        player = cinema.player

        # #141 Option B contract: 0ms instant single-click pause kept on _video_widget (no _click_timer).
        assert not hasattr(player, "_click_timer")
        assert not hasattr(player, "_single_click_timer")
        assert player.top_back_btn.objectName() == "cinemaTopBackBtn"

        fake_mp = _FakeMp(player)
        player._mp = fake_mp
        play_ep_calls: list[str] = []

        def _fake_play_episode(item, route, ep, *, resume_ms=0, headers=None, **_kw):
            player._cur_item = item
            player._cur_route = route
            player._cur_episode = ep
            player._user_paused_or_stopped = False
            player._dur_ms = fake_mp.dur
            fake_mp.play()
            play_ep_calls.append(ep.url)
            return True

        monkeypatch.setattr(player, "play_episode", _fake_play_episode)

        # Single-click on _video_widget pauses immediately (0ms, no timer delay).
        vw = QWidget(player._stage_stack)
        vw.resize(640, 360)
        vw.installEventFilter(player)
        player._stage_stack.addWidget(vw)
        player._stage_stack.setCurrentWidget(vw)
        player._video_widget = vw

        item = _cinema_item(1, playable=True, routes_count=2)
        player.play_episode(item, item.routes[0], item.routes[0].episodes[0])
        assert fake_mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        pt = QPointF(100.0, 100.0)
        QApplication.sendEvent(
            vw, QMouseEvent(QEvent.MouseButtonPress, pt, pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        )
        QApplication.sendEvent(
            vw, QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
        )
        assert fake_mp.playbackState() == QMediaPlayer.PlaybackState.PausedState

        # A. Open unplayable item with slow detail fetch + active playback, then click "‹ 返回海报墙".
        detail_started = threading.Event()
        detail_release = threading.Event()
        resolved_item = _cinema_item(10, playable=True, routes_count=2)

        def _slow_detail(_src, _it, **_kw):
            detail_started.set()
            detail_release.wait(timeout=3.0)
            return resolved_item

        monkeypatch.setattr(pc_mod, "fetch_cinema_detail", _slow_detail)
        monkeypatch.setattr(pc_mod, "match_playable_routes", lambda *_a, **_kw: resolved_item.routes)

        # Start playing first, then open slow item so worker is in flight while in cinema_watch.
        play_ep_calls.clear()
        fake_mp.play()
        src_id = cinema._sources[0].id if cinema._sources else "src_1"
        unplayable_item = _cinema_item(10, playable=False)
        from dataclasses import replace as dc_replace

        unplayable_item = dc_replace(unplayable_item, source_id=src_id)
        cinema.open_item(unplayable_item, auto_play=True)
        assert detail_started.wait(timeout=3.0)
        assert cinema._current_section == "cinema_watch"
        gen_in_watch = cinema._play_gen
        prev_stops = fake_mp.stop_calls

        back_btn = next(
            b for b in cinema._watch_hdr.findChildren(QPushButton) if "返回海报墙" in b.text()
        )
        back_btn.click()
        qapp.processEvents()

        assert cinema._current_section == "cinema_discover"
        assert cinema._play_gen > gen_in_watch
        assert fake_mp.stop_calls > prev_stops
        assert player._load_watchdog.isActive() is False
        assert active_media_owner() != "cinema"

        # Unblock slow open_item detail worker & fire failover + load_watchdog -> ZERO background playback!
        detail_release.set()
        time.sleep(0.05)
        _flush_qt(qapp, rounds=5)
        cinema._on_player_failover("晚到故障")
        player._on_load_timeout()
        qapp.processEvents()
        assert play_ep_calls == []
        assert fake_mp.playbackState() == QMediaPlayer.PlaybackState.StoppedState

        # B. In-flight preflight worker cancelled when pressing Esc in non-fullscreen cinema_watch.
        preflight_started = threading.Event()
        preflight_release = threading.Event()

        def _slow_verify(_url, **_kw):
            preflight_started.set()
            preflight_release.wait(timeout=3.0)
            return True

        monkeypatch.setattr(pc_mod, "verify_stream_url", _slow_verify)
        cinema.open_item(item, auto_play=True)
        assert preflight_started.wait(timeout=3.0)
        assert win._current_workspace == "cinema"
        assert win._current_page == "cinema_watch"
        assert cinema._fullscreen is False
        gen_before_esc = cinema._play_gen
        fake_mp.play()
        assert fake_mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState

        win._handle_escape()
        qapp.processEvents()
        assert win._current_page == "cinema_discover"
        assert cinema._current_section == "cinema_discover"
        assert cinema._play_gen > gen_before_esc
        assert fake_mp.playbackState() != QMediaPlayer.PlaybackState.PlayingState

        # Unblock preflight worker & fire failover / load_watchdog -> ZERO playback in background!
        preflight_release.set()
        time.sleep(0.05)
        _flush_qt(qapp, rounds=5)
        cinema._on_player_failover("Esc 后晚到故障")
        player._on_load_timeout()
        qapp.processEvents()
        assert play_ep_calls == []
        assert fake_mp.playbackState() != QMediaPlayer.PlaybackState.PlayingState
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 5. Live stop-back, audio-only exit & paused no-failover


def test_live_stop_back_btn_audio_only_exit_and_paused_no_failover(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core.live_catalog import LiveChannel
    from cozone.core.settings import Settings
    from cozone.gui.studio.page_live import LiveHubPage

    class _Host:
        def __init__(self) -> None:
            self.s = Settings(out_dir=str(tmp_path / "dl"))
            self.s.health_probe = False

    class _FakeLivePlayer(QWidget):
        playback_failed = Signal(str)
        playback_started = Signal()
        fullscreen_toggled = Signal(bool)
        playback_generation_changed = Signal(int)
        media_info_changed = Signal(str)
        live_timeshift_changed = Signal(int)

        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self._gen = 0
            self._playing = False
            self.stop_calls = 0
            self.toggle_calls = 0
            self.played_urls: list[str] = []

        def is_playing(self) -> bool:
            return self._playing

        def set_live_mode(self, _enabled: bool) -> None:
            pass

        def set_live_timeshift_available(self, _avail: bool, *, shift_seconds: int = 0) -> None:
            pass

        def play_episode(self, _item, _route, ep, **_kw) -> bool:
            self._gen += 1
            self._playing = True
            self.played_urls.append(ep.url)
            self.playback_generation_changed.emit(self._gen)
            self.playback_started.emit()
            return True

        def stop_playback(self, *, keep_fullscreen: bool = False) -> None:
            self.stop_calls += 1
            self._playing = False

        def toggle_play(self) -> None:
            self.toggle_calls += 1
            self._playing = not self._playing

        def exit_fullscreen(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

    ch_main = LiveChannel(
        key="ch-main",
        name="综合频道 HD",
        provider="测试源",
        country="CN",
        language="中文",
        category="综合",
        url="https://live.example.invalid/main.m3u8",
        source_type="hls",
        group="央视",
    )
    ch_alt = LiveChannel(
        key="ch-alt",
        name="综合频道 备用",
        provider="测试源",
        country="CN",
        language="中文",
        category="综合",
        url="https://live.example.invalid/alt.m3u8",
        source_type="hls",
        group="央视",
    )

    page = LiveHubPage(_Host(), auto_probe=False)
    fake_player = _FakeLivePlayer(page)
    page._player = fake_player
    page.stage.addWidget(fake_player)
    page.resize(1120, 760)
    page.show()
    qapp.processEvents()

    try:
        # A. liveStopBackBtn (zero emoji) stops playback back to placeholder.
        stop_btn = page.findChild(QPushButton, "liveStopBackBtn")
        assert stop_btn is page.stop_back_btn
        assert not _EMOJI_RE.search(stop_btn.text())
        assert not _EMOJI_RE.search(stop_btn.toolTip())

        page._channels = [ch_main, ch_alt]
        page._visible_channels = [ch_main, ch_alt]
        page._play_channel(ch_main, reset_auto=True)
        qapp.processEvents()
        assert stop_btn.isVisible() is True
        assert page.stage.currentWidget() is fake_player

        # #142 Option B compatibility: clicking stop_back_btn invokes player.stop_playback() and resets stage.
        stops_before = fake_player.stop_calls
        stop_btn.click()
        qapp.processEvents()
        assert fake_player.stop_calls == stops_before + 1
        assert page._current_channel is None
        assert page.stage.currentWidget() is page.placeholder
        assert stop_btn.isVisible() is False

        # B. Workspace exit (hideEvent) stops audio_only Live when no active MiniPiPWindow exists.
        page.audio_only_check.setChecked(True)
        page._pip_keep_alive = False
        page._play_channel(ch_main, reset_auto=True)
        qapp.processEvents()
        assert page._current_channel is ch_main
        stops_before = fake_player.stop_calls
        page.hide()
        qapp.processEvents()
        assert fake_player.stop_calls > stops_before
        assert page._current_channel is None
        assert page.stage.currentWidget() is page.placeholder

        # C. Paused Live MUST NOT auto-failover to another channel.
        page.audio_only_check.setChecked(False)
        page.show()
        qapp.processEvents()
        page.auto_failover_check.setChecked(True)
        fake_player.played_urls.clear()
        page._play_channel(ch_main, reset_auto=True)
        qapp.processEvents()
        assert fake_player.played_urls == [ch_main.url]
        assert fake_player.is_playing() is True

        page.pause_if_playing()
        qapp.processEvents()
        assert fake_player.is_playing() is False
        # Trigger playback failure callback after pause: must NOT failover to ch_alt!
        page._on_playback_failed("暂停后超时")
        qapp.processEvents()
        assert fake_player.played_urls == [ch_main.url]
        assert page._current_channel is ch_main
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 6. Nav dedup, Ctrl+2, Discover & Music


def test_nav_rail_disambiguation_workspace_ctrl2_discover_dedup_and_music_bottom_bar(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cozone.gui.studio import window as window_mod

    # A. Nav rail disambiguates "片库" (cinema_discover) vs "搜源" (discover) with zero "发现" collision.
    assert window_mod._SHORT_NAV_LABELS["cinema_discover"] == "片库"
    assert window_mod._SHORT_NAV_LABELS["discover"] == "搜源"
    all_full_labels = [
        lbl
        for group in (
            window_mod._CINEMA_NAV_ITEMS,
            window_mod._LIVE_NAV_ITEMS,
            window_mod._MUSIC_NAV_ITEMS,
            window_mod._NAV_ITEMS,
        )
        for _k, lbl, _i in group
    ]
    assert "发现" not in all_full_labels
    assert "发现" not in window_mod._SHORT_NAV_LABELS.values()

    win = _make_studio_window(tmp_path, monkeypatch)
    win.resize(1280, 820)
    win.show()
    qapp.processEvents()

    try:
        # B. Ctrl+2 stays inside active workspace (cinema / live / music) instead of jumping to grab!
        assert win._workspace_nav_shortcuts[2].key() == QKeySequence("Ctrl+2")
        win.switch_workspace("cinema", target_page="cinema_discover")
        qapp.processEvents()
        # C05: Ctrl+2 shares click guard when no movie is selected, staying in cinema workspace
        win._switch_workspace_nav_index(2)
        qapp.processEvents()
        assert win._current_workspace == "cinema"
        assert win._current_page == "cinema_discover"
        win._switch_workspace_nav_index(3)
        qapp.processEvents()
        assert win._current_workspace == "cinema"
        assert win._current_page == "cinema_watchlist"

        win.switch_workspace("live", target_page="live_home")
        qapp.processEvents()
        win._switch_workspace_nav_index(2)
        qapp.processEvents()
        assert win._current_workspace == "live"
        assert win._current_page == "live_fav"

        win.switch_workspace("music", target_page="music_discover")
        qapp.processEvents()
        win._switch_workspace_nav_index(2)
        qapp.processEvents()
        assert win._current_workspace == "music"
        assert win._current_page == "music_cnhifi"

        win.switch_workspace("grab", target_page="capture")
        qapp.processEvents()
        win._switch_workspace_nav_index(2)
        qapp.processEvents()
        assert win._current_workspace == "grab"
        assert win._current_page == "discover"

        # C. DiscoverHubPage hides duplicate child search bars, syncs fed_input across tabs,
        #    and routes netdisk "用当前词搜无损音乐" to MusicHubPage (music_search_requested).
        disc = win.page_discover
        assert disc is not None
        disc.ensure_tab("magnet")
        disc.ensure_tab("netdisk")
        disc.ensure_tab("ebooks")
        qapp.processEvents()

        mag = disc._widgets["magnet"]
        nd = disc._widgets["netdisk"]
        eb = disc._widgets["ebooks"]

        assert mag.keyword.isHidden() is True
        assert mag.start_button.isHidden() is True
        assert nd._search_bar.isHidden() is True
        assert eb.query_edit.isHidden() is True
        assert eb.search_button.isHidden() is True

        disc.ensure_tab("magnet")
        disc.fed_input.setText("星际穿越 4K")
        qapp.processEvents()
        assert mag.keyword.text() == "星际穿越 4K"

        disc.ensure_tab("netdisk")
        qapp.processEvents()
        assert nd.keyword.text() == "星际穿越 4K"

        disc.ensure_tab("ebooks")
        qapp.processEvents()
        assert eb.query_edit.text() == "星际穿越 4K"

        # Route netdisk cross-search "用当前词搜无损音乐" -> MusicHubPage (NOT legacy MusicWorkspace).
        disc.ensure_tab("netdisk")
        disc.fed_input.setText("夜曲 FLAC")
        qapp.processEvents()

        music_signals: list[str] = []
        disc.music_search_requested.connect(music_signals.append)
        music_page = win._ensure_music_page()
        search_calls: list[str] = []
        monkeypatch.setattr(music_page, "search_keyword", lambda kw: search_calls.append(str(kw)))

        cross_menu = nd.cross_btn.menu()
        assert cross_menu is not None
        music_act = next(a for a in cross_menu.actions() if "无损音乐" in a.text())
        music_act.trigger()
        qapp.processEvents()

        assert music_signals == ["夜曲 FLAC"]
        assert search_calls == ["夜曲 FLAC"]
        assert win._current_workspace == "music"
        assert "music" not in disc._widgets

        # D. MusicHubPage hides bottom_bar on music_player, shows on music_discover,
        #    and pause_if_playing() cancels pending _stream_worker.
        music_page.set_section("music_player")
        qapp.processEvents()
        assert music_page.bottom_bar.isHidden() is True

        music_page.set_section("music_discover")
        qapp.processEvents()
        assert music_page.bottom_bar.isHidden() is False

        worker_started = threading.Event()
        worker_release = threading.Event()
        late_done_hits: list[int] = []

        def _slow_stream_work(stop):
            worker_started.set()
            worker_release.wait(timeout=3.0)
            return QUrl("https://cdn.example.invalid/late-track.flac")

        music_page._spawn_stream_worker(_slow_stream_work, lambda _r, _e: late_done_hits.append(1))
        assert worker_started.wait(timeout=3.0)
        assert music_page._stream_worker is not None
        seq_before = music_page._resolve_seq

        music_page.pause_if_playing()
        qapp.processEvents()
        assert music_page._resolve_seq > seq_before
        assert music_page._stream_worker is None

        worker_release.set()
        time.sleep(0.05)
        _flush_qt(qapp, rounds=4)
        assert late_done_hits == []
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)

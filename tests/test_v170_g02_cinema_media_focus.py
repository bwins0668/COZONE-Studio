"""COZONE Studio v1.7.0 WS-D2 (G02) offline regression & contract verification suite.

Covers:
1. CinemaHubPage <60ms tab-away-and-back skeleton recovery & deferred startup store warming.
2. CinemaHubPage _needs_viewport_repaint_on_show poster repaint flush across hide/show.
3. Fullscreen CinemaPlayerWindow media-focus preemption pause WITHOUT exiting fullscreen.
4. LibraryPage Lightbox PausedState media-focus retention + hardware Play/Pause resume,
   with release on StoppedState, external focus preemption, and Lightbox close.
5. JavdbPlayerHost QVideoSink disconnect on re-hook, _frame_transform.transform_changed
   subscription, and clean shutdown() disconnection.
6. MiniPiPWindow _audio_out (and fallback _audio) volume & mute control.
7. StudioLibraryDelegate (library_model.py) derived (QFont, QFontMetrics) cache hit.
8. Static hygiene across all 5 G02 studio files (UTF-8 LF, 0 #RRGGBB hex, tooltips <= 20 chars).
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QModelIndex, QObject, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem, QWidget

from cozone.core import settings as _settings
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_store import CinemaStore, WatchHistoryEntry
from cozone.core.library import Library
from cozone.gui.studio import javdb_player_host as javdb_host_mod
from cozone.gui.studio import library_model as library_model_mod
from cozone.gui.studio import media_focus as media_focus_mod
from cozone.gui.studio import page_cinema as page_cinema_mod
from cozone.gui.studio import page_library as page_library_mod
from cozone.gui.studio import pip_window as pip_window_mod
from cozone.gui.studio.library_model import StudioLibraryDelegate, _ROLE_FILE_EXISTS, _ROLE_ROW, _ROLE_THUMB_STATE
from cozone.gui.studio.page_cinema import CinemaHubPage
from cozone.gui.studio.page_library import LibraryPage
from cozone.gui.studio.pip_window import MiniPiPWindow
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}\b")

G02_STUDIO_FILES = (
    "cozone/gui/studio/page_cinema.py",
    "cozone/gui/studio/javdb_player_host.py",
    "cozone/gui/studio/pip_window.py",
    "cozone/gui/studio/page_library.py",
    "cozone/gui/studio/library_model.py",
)


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _reset_media_focus_bus():
    media_focus_mod.reset_media_focus_for_tests()
    yield
    media_focus_mod.reset_media_focus_for_tests()


def _flush(app: QApplication, ticks: int = 5) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


class _FakeCinemaHost(QObject):
    toast_requested = Signal(str)

    def __init__(self, out_dir: Path) -> None:
        super().__init__()
        self.s = SimpleNamespace(proxy_for=lambda _name: "", out_dir=str(out_dir))
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)


class _FakeLibraryHost(QObject):
    library_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, lib: Library, out_dir: Path) -> None:
        super().__init__()
        self.library = lib
        self._lib_problem = ""
        self.s = SimpleNamespace(out_dir=str(out_dir), bt_skip_dirs=lambda: ())
        self.sched = None
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)


# ==============================================================================
# 1. CinemaHubPage: Deferred Startup Store Warm + <60ms Tab-Away Skeleton Recovery
# ==============================================================================


def test_cinema_hub_defers_startup_store_and_recovers_after_sub60ms_hide(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: app_root)

    warm_calls: list[int] = []
    watchlist_calls: list[int] = []
    continue_calls: list[int] = []
    curated_calls: list[str] = []

    orig_warm = page_cinema_mod.warm_rating_cache
    monkeypatch.setattr(
        page_cinema_mod,
        "warm_rating_cache",
        lambda store: (warm_calls.append(1), orig_warm(store))[1],
    )

    orig_list_wl = CinemaStore.list_watchlist

    def _spy_list_wl(self, *args, **kwargs):
        watchlist_calls.append(1)
        return orig_list_wl(self, *args, **kwargs)

    monkeypatch.setattr(CinemaStore, "list_watchlist", _spy_list_wl)

    orig_refresh_cont = CinemaHubPage._refresh_continue_bar

    def _spy_refresh_cont(self, *args, **kwargs):
        continue_calls.append(1)
        return orig_refresh_cont(self, *args, **kwargs)

    monkeypatch.setattr(CinemaHubPage, "_refresh_continue_bar", _spy_refresh_cont)

    sample_items = [
        CinemaItem(
            key="s1:v1",
            title="测试影片甲",
            source_id="s1",
            source_name="片源一",
            vod_id="v1",
            poster_url="",
        )
    ]

    def _fake_curated(self, vertical_id: str) -> None:
        curated_calls.append(vertical_id)
        self.catalog_status_lbl.setText(f"共 {len(sample_items)} 部可播")
        self._show_grid_items(sample_items, "暂无精选")

    monkeypatch.setattr(CinemaHubPage, "_load_curated_vertical", _fake_curated)
    monkeypatch.setenv("OG_CINEMA_AUTO_LOAD", "1")

    host = _FakeCinemaHost(tmp_path / "dl")
    page = CinemaHubPage(host)
    try:
        # 1) __init__ defers warm_rating_cache, list_watchlist, and _refresh_continue_bar
        assert warm_calls == [], "warm_rating_cache must be deferred out of CinemaHubPage.__init__"
        assert watchlist_calls == [], "list_watchlist must be deferred out of CinemaHubPage.__init__"
        assert continue_calls == [], "_refresh_continue_bar must be deferred out of CinemaHubPage.__init__"
        assert page._loaded_once is False

        # 2) set_section("cinema_discover") starts 60ms timer WITHOUT prematurely setting _loaded_once=True
        page.set_section("cinema_discover")
        assert page._init_load_timer.isActive() is True
        assert page._loaded_once is False
        assert curated_calls == []

        # 3) User switches away within <60ms -> hideEvent stops timers while _loaded_once stays False
        page.show()
        _flush(qapp, ticks=2)
        assert page._init_load_timer.isActive() is True
        assert page._loaded_once is False

        page.hide()
        _flush(qapp, ticks=2)
        assert page._init_load_timer.isActive() is False
        assert page._loaded_once is False
        assert curated_calls == []

        # 4) User returns -> showEvent immediately triggers _load_discover() and recovers from skeleton!
        page.show()
        _flush(qapp, ticks=3)
        assert page._loaded_once is True
        assert curated_calls == ["curated"]
        assert len(warm_calls) == 1
        assert len(watchlist_calls) == 1
        assert len(continue_calls) >= 1
        assert "正在加载片单" not in page.catalog_status_lbl.text()
        assert len(page.grid_model.all_items()) == 1
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(qapp)


def test_cinema_hub_direct_refresh_continue_bar_works_before_timer_tick(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: app_root)

    store = CinemaStore(app_root)
    store.save_progress(
        item_key="s1:v9",
        title="续播样片",
        source_id="s1",
        episode_name="第1集",
        position_ms=95_000,
        duration_ms=3_600_000,
    )

    host = _FakeCinemaHost(tmp_path / "dl")
    page = CinemaHubPage(host)
    try:
        assert page._startup_store_warmed is False
        # Direct call before _init_load_timer tick still populates continue bar cleanly
        page._refresh_continue_bar()
        assert "s1:v9" in page._continue_card_by_key
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(qapp)


# ==============================================================================
# 2. CinemaHubPage: Lost Poster Repaint Flag Flush on Show
# ==============================================================================


def test_cinema_hub_flushes_viewport_repaint_on_show_after_hide_cancels_pending_posters(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: app_root)

    host = _FakeCinemaHost(tmp_path / "dl")
    page = CinemaHubPage(host)
    try:
        page._loaded_once = True
        page.resize(960, 640)
        page.show()
        _flush(qapp)

        # Schedule pending poster update then immediately hide before 16ms coalescer fires
        page._schedule_grid_repaint(poster_url="https://cdn.example.invalid/poster-a.jpg")
        assert page._pending_poster_urls == {"https://cdn.example.invalid/poster-a.jpg"}
        assert page._needs_viewport_repaint_on_show is False

        page.hide()
        _flush(qapp)
        assert page._pending_poster_urls == set()
        assert page._needs_viewport_repaint_on_show is True

        # Spy on viewport().update() when page becomes visible again
        vp = page.grid_view.viewport()
        update_calls: list[int] = []
        orig_update = vp.update

        def _spy_update(*args, **kwargs):
            update_calls.append(1)
            return orig_update(*args, **kwargs)

        monkeypatch.setattr(vp, "update", _spy_update)

        page.show()
        _flush(qapp)
        assert page._needs_viewport_repaint_on_show is False
        assert len(update_calls) >= 1, "showEvent must flush grid_view.viewport().update()"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(qapp)


# ==============================================================================
# 3. CinemaHubPage: Fullscreen Media-Focus Preemption Pause Without Exiting FS
# ==============================================================================


def test_cinema_fullscreen_preempted_by_other_surface_pauses_without_exiting_fullscreen(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: app_root)

    class _FakeFullscreenPlayer:
        def __init__(self) -> None:
            self.is_fullscreen = True
            self._playing = True
            self.exit_fs_calls = 0
            self.pause_calls = 0
            self.release_mem_calls = 0

        def is_playing(self) -> bool:
            return self._playing

        def pause_if_playing(self) -> None:
            self.pause_calls += 1
            self._playing = False

        def toggle_play(self) -> None:
            self._playing = not self._playing

        def exit_fullscreen(self) -> None:
            self.exit_fs_calls += 1
            self.is_fullscreen = False

        def release_idle_memory(self) -> None:
            self.release_mem_calls += 1

    host = _FakeCinemaHost(tmp_path / "dl")
    page = CinemaHubPage(host)
    try:
        fake_player = _FakeFullscreenPlayer()
        page._watch_built = True
        page.__dict__["player"] = fake_player
        page._fullscreen = True

        # Cinema claims media focus while playing in fullscreen
        page._claim_cinema_focus()
        assert media_focus_mod.active_media_owner() == "cinema"
        assert fake_player.is_playing() is True
        assert fake_player.is_fullscreen is True

        # Live / Music / Library claims media focus -> MUST pause Cinema WITHOUT exiting fullscreen!
        media_focus_mod.claim_media_focus("live", lambda: None)
        assert media_focus_mod.active_media_owner() == "live"
        assert fake_player.is_playing() is False
        assert fake_player.pause_calls == 1
        assert fake_player.exit_fs_calls == 0, "Media focus preemption must NOT exit fullscreen"
        assert fake_player.is_fullscreen is True
        assert page._fullscreen is True

        # Existing pause_if_playing(force=False) keeps fullscreen protection; force=True exits fullscreen
        fake_player._playing = True
        page.pause_if_playing(force=False)
        assert fake_player.is_playing() is True
        assert fake_player.exit_fs_calls == 0

        page.pause_if_playing(force=True)
        assert fake_player.is_playing() is False
        assert fake_player.exit_fs_calls == 1
    finally:
        page._watch_built = False
        page.__dict__.pop("player", None)
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(qapp)


# ==============================================================================
# 4. LibraryPage: Lightbox PausedState Media-Focus Retention + Hardware Resume
# ==============================================================================


class _FakeLightboxMp(QObject):
    positionChanged = Signal(int)
    mediaStatusChanged = Signal(object)
    playbackStateChanged = Signal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self._pos = 0

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self._pos

    def duration(self) -> int:
        return 60_000

    def play(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.playbackStateChanged.emit(self._state)


class _FakeLightboxWidget(QWidget):
    def __init__(self, mp: _FakeLightboxMp, parent=None) -> None:
        super().__init__(parent)
        self._mp = mp

    def _toggle_media_play(self) -> None:
        if self._mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._mp.pause()
        else:
            self._mp.play()

    def stop_media(self) -> None:
        self._mp.stop()


def test_library_lightbox_retains_media_focus_on_pause_and_resumes_on_hardware_key(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "app"
    dl_root = tmp_path / "dl"
    app_root.mkdir(parents=True, exist_ok=True)
    dl_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_settings, "app_dir", lambda: app_root)

    lib = Library(app_root / "library.db")
    host = _FakeLibraryHost(lib, dl_root)
    page = LibraryPage(host)
    mp = _FakeLightboxMp(page)
    lb = _FakeLightboxWidget(mp, page)
    try:
        page.__dict__["lightbox"] = lb
        page._hook_lightbox_player(mp)

        # 1) Playing claims "library" media focus
        mp.play()
        assert media_focus_mod.active_media_owner() == "library"
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState

        # 2) Pausing via hardware toggle_play retains "library" focus -> pressing again resumes!
        assert media_focus_mod.dispatch_media_action("toggle_play") is True
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PausedState
        assert media_focus_mod.active_media_owner() == "library", "PausedState must retain library media focus"

        assert media_focus_mod.dispatch_media_action("toggle_play") is True
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        assert media_focus_mod.active_media_owner() == "library"

        # 3) Hardware pause action also retains "library" focus so hardware play resumes
        assert media_focus_mod.dispatch_media_action("pause") is True
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PausedState
        assert media_focus_mod.active_media_owner() == "library"

        assert media_focus_mod.dispatch_media_action("play") is True
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        assert media_focus_mod.active_media_owner() == "library"

        # 4) StoppedState releases "library" focus
        mp.stop()
        assert media_focus_mod.active_media_owner() is None

        # 5) External focus preemption pauses Lightbox and releases "library" focus
        mp.play()
        assert media_focus_mod.active_media_owner() == "library"
        media_focus_mod.claim_media_focus("music", lambda: None)
        assert media_focus_mod.active_media_owner() == "music"
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PausedState

        # 6) Lightbox close releases "library" focus cleanly
        mp.play()
        assert media_focus_mod.active_media_owner() == "library"
        page._close_lightbox()
        assert media_focus_mod.active_media_owner() is None
        assert mp.playbackState() == QMediaPlayer.PlaybackState.StoppedState
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(qapp)


# ==============================================================================
# 5. JavdbPlayerHost: Sink Disconnect on Re-Hook, Transform Signal & Shutdown
# ==============================================================================


class _FakeFrame:
    def __init__(self, valid: bool = True) -> None:
        self._valid = valid

    def isValid(self) -> bool:  # noqa: N802
        return self._valid


class _TrackingVideoSink(QObject):
    videoFrameChanged = Signal(object)


class _FakeJavdbMp(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def hasVideo(self) -> bool:  # noqa: N802
        return False


def test_javdb_player_host_disconnects_previous_sink_tracks_transform_and_cleans_on_shutdown(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_settings, "app_dir", lambda: app_root)

    host = javdb_host_mod.JavdbPlayerHost(lambda: None, standalone=True)
    mp = _FakeJavdbMp(host)
    sink_a = _TrackingVideoSink(host)
    sink_b = _TrackingVideoSink(host)
    active_sink = {"sink": sink_a}
    try:
        host.player._mp = mp
        monkeypatch.setattr(host.player, "video_sink", lambda: active_sink["sink"])

        # Initial attach hooks mp, sink_a, and player._frame_transform
        host._attach_media_player_hooks(mp)
        assert host._hooked_mp is mp
        assert host._hooked_sink is sink_a
        assert host._hooked_transform is host.player._frame_transform

        # Swap active video sink and fire _frame_transform.transform_changed on the SAME mp
        active_sink["sink"] = sink_b
        host.player._frame_transform.transform_changed.emit(90, True)
        assert host._hooked_sink is sink_b

        # Stale sink_a MUST be disconnected (no signal leak)
        host._first_frame_observed = False
        sink_a.videoFrameChanged.emit(_FakeFrame(True))
        assert host._first_frame_observed is False, "Previous QVideoSink must be disconnected before replacing"

        # Active sink_b receives videoFrameChanged
        sink_b.videoFrameChanged.emit(_FakeFrame(True))
        assert host._first_frame_observed is True

        # shutdown() cleanly disconnects both sink_b and _frame_transform.transform_changed
        host.shutdown()
        assert host._hooked_mp is None
        assert host._hooked_sink is None
        assert host._hooked_transform is None

        host._first_frame_observed = False
        sink_b.videoFrameChanged.emit(_FakeFrame(True))
        assert host._first_frame_observed is False

        # Emitting transform_changed after shutdown must NOT re-hook sink
        host.player._frame_transform.transform_changed.emit(180, False)
        assert host._hooked_sink is None
    finally:
        host.shutdown()
        host.close()
        host.deleteLater()
        _flush(qapp)


# ==============================================================================
# 6. MiniPiPWindow: _audio_out (and fallback _audio) Volume & Mute Control
# ==============================================================================


class _FakeAudioOutput(QObject):
    def __init__(self, initial_vol: float = 0.5, muted: bool = False, parent=None) -> None:
        super().__init__(parent)
        self._vol = float(initial_vol)
        self._muted = bool(muted)

    def volume(self) -> float:
        return self._vol

    def setVolume(self, v: float) -> None:  # noqa: N802
        self._vol = float(v)

    def isMuted(self) -> bool:  # noqa: N802
        return self._muted

    def setMuted(self, m: bool) -> None:  # noqa: N802
        self._muted = bool(m)


class _AudioOutOnlyPlayer(QWidget):
    def __init__(self, audio_out: _FakeAudioOutput | None = None, audio: _FakeAudioOutput | None = None) -> None:
        super().__init__()
        self._audio_out = audio_out
        self._audio = audio

    def is_playing(self) -> bool:
        return True

    def video_sink(self):
        return None


def test_pip_window_controls_audio_out_volume_and_mute(qapp: QApplication) -> None:
    pip = MiniPiPWindow()
    audio_out = _FakeAudioOutput(initial_vol=0.42, muted=False)
    player_a = _AudioOutOnlyPlayer(audio_out=audio_out)
    legacy_audio = _FakeAudioOutput(initial_vol=0.25, muted=True)
    player_b = _AudioOutOnlyPlayer(audio_out=None, audio=legacy_audio)
    try:
        pip._player = player_a
        pip._active = True

        # Sync volume from player._audio_out
        pip._sync_vol_from_player()
        assert pip.vol_slider.value() == 42

        # Slider change drives player._audio_out.setVolume
        pip._on_vol_slider_changed(73)
        assert abs(audio_out.volume() - 0.73) < 1e-6

        # Mute button toggles player._audio_out.setMuted
        assert audio_out.isMuted() is False
        pip._on_mute()
        assert audio_out.isMuted() is True
        pip._on_mute()
        assert audio_out.isMuted() is False

        # Fallback to legacy _audio still works when _audio_out is None
        pip._player = player_b
        pip._sync_vol_from_player()
        assert pip.vol_slider.value() == 25
        pip._on_vol_slider_changed(60)
        assert abs(legacy_audio.volume() - 0.60) < 1e-6
        assert legacy_audio.isMuted() is True
        pip._on_mute()
        assert legacy_audio.isMuted() is False
    finally:
        pip.shutdown()
        pip.close()
        pip.deleteLater()
        player_a.deleteLater()
        player_b.deleteLater()
        _flush(qapp)


# ==============================================================================
# 7. StudioLibraryDelegate: Derived (QFont, QFontMetrics) Cache Hit
# ==============================================================================


class _StubIndex:
    def __init__(self, row_data: dict, pix: QPixmap | None = None, exists: bool = True) -> None:
        self._row = row_data
        self._pix = pix
        self._exists = exists

    def data(self, role: int):
        if role == _ROLE_ROW:
            return self._row
        if role == Qt.DecorationRole:
            return self._pix
        if role == _ROLE_THUMB_STATE:
            return "ready"
        if role == _ROLE_FILE_EXISTS:
            return self._exists
        return None

    def model(self):
        return None


def test_library_delegate_caches_derived_font_and_font_metrics_across_frames(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_theme = studio_theme.name
    studio_theme.apply("obsidian", app=qapp, accent="cobalt", reduced_motion=True)

    fm_inits: list[int] = []
    mono_inits: list[int] = []

    orig_qfm = library_model_mod.QFontMetrics
    orig_mono = library_model_mod.mono_font

    def _spy_qfm(*args, **kwargs):
        fm_inits.append(1)
        return orig_qfm(*args, **kwargs)

    def _spy_mono(*args, **kwargs):
        mono_inits.append(1)
        return orig_mono(*args, **kwargs)

    monkeypatch.setattr(library_model_mod, "QFontMetrics", _spy_qfm)
    monkeypatch.setattr(library_model_mod, "mono_font", _spy_mono)

    delegate = StudioLibraryDelegate()
    try:
        row = {
            "id": "r1",
            "work_id": "w1",
            "platform": "youtube",
            "author": "演示作者",
            "caption": "演示标题",
            "n_files": 2,
            "size": 1024 * 1024,
            "favorite": True,
            "is_new": True,
            "duration_sec": 125,
            "tags": ["测试", "高清"],
        }
        pix = QPixmap(64, 48)
        pix.fill(QColor(60, 80, 110))
        idx = _StubIndex(row, pix=pix, exists=False)

        canvas = QImage(320, 260, QImage.Format_ARGB32)
        canvas.fill(QColor(0, 0, 0))
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 220, 240)
        opt.font = QFont("Microsoft YaHei UI", 9)

        # First paint builds the cache entry for (option.font.key(), studio_theme.name)
        painter = QPainter(canvas)
        delegate.set_view_mode("grid")
        delegate.paint(painter, opt, idx)  # type: ignore[arg-type]
        painter.end()

        first_fm_count = len(fm_inits)
        first_mono_count = len(mono_inits)
        assert first_fm_count > 0
        assert first_mono_count > 0
        assert (opt.font.key(), "obsidian") in delegate._font_metrics_cache

        # Next 15 grid & list paints MUST hit cache with ZERO new QFontMetrics or mono_font allocations!
        painter = QPainter(canvas)
        for i in range(15):
            delegate.set_view_mode("list" if i % 2 else "grid")
            delegate.paint(painter, opt, idx)  # type: ignore[arg-type]
        painter.end()

        assert len(fm_inits) == first_fm_count, "Repeated paints must not reallocate QFontMetrics"
        assert len(mono_inits) == first_mono_count, "Repeated paints must not reallocate mono_font"

        # Switching theme invalidates and rebuilds for the new theme name
        studio_theme.apply("alabaster", app=qapp, accent="cobalt", reduced_motion=True)
        delegate.apply_theme()
        assert delegate._font_metrics_cache == {}

        painter = QPainter(canvas)
        delegate.set_view_mode("grid")
        delegate.paint(painter, opt, idx)  # type: ignore[arg-type]
        painter.end()
        assert (opt.font.key(), "alabaster") in delegate._font_metrics_cache
        after_switch_fm = len(fm_inits)

        painter = QPainter(canvas)
        delegate.paint(painter, opt, idx)  # type: ignore[arg-type]
        painter.end()
        assert len(fm_inits) == after_switch_fm
    finally:
        studio_theme.apply(orig_theme, app=qapp, accent="cobalt", reduced_motion=True)
        delegate.deleteLater()
        _flush(qapp)


# ==============================================================================
# 8. Static Hygiene Across All 5 G02 Studio Files
# ==============================================================================


def test_g02_studio_files_static_hygiene() -> None:
    for rel in G02_STUDIO_FILES:
        path = REPO_ROOT / rel
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {rel}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {rel}"
        text = raw.decode("utf-8")
        assert HEX_COLOR_RE.findall(text) == [], f"Hardcoded #RRGGBB hex found in {rel}"
        tree = ast.parse(text, filename=rel)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                compact = re.sub(r"\s+", "", node.args[0].value)
                assert len(compact) <= 20, f"setToolTip > 20 chars in {rel}:{node.lineno}: {node.args[0].value!r}"

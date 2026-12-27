"""COZONE Studio v1.6.0 F05: Software-decode HW-env restoration & generation rebind,
playback main-thread tick optimization, CinemaPlayerWindow shortcut contract alignment,
skeleton timer visibility governance, and DbGalleryOverlay theme re-tint.

Strictly 100% offline: all files & state live under ``tmp_path`` with zero network calls.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtGui import QColor, QImage, QKeyEvent, QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QStackedWidget, QVBoxLayout, QWidget

from cozone.core import db_credentials, settings
from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.javdb_models import JavdbStreamCandidate
from cozone.core.settings import Settings
from cozone.gui.studio import motion as M
from cozone.gui.studio.db_gallery import DbGalleryOverlay
from cozone.gui.studio.skeleton_views import SKELETON_PRESETS, StudioSkeletonView, WaveProgressStrip
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_HW_ENV_KEY = "QT_FFMPEG_DECODING_HW_DEVICE_TYPES"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cozone.gui.studio.media_focus import reset_media_focus_for_tests

    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel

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
    monkeypatch.setenv("COZONE_NO_DESKTOP_SHORTCUT", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    for mod_name in (
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.cinema_player_window",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        M.set_force_motion_for_tests(False)
        studio_theme.apply(
            prev_pref,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
            reduced_motion=prev_reduced,
            motion_feel=prev_feel,
        )
        reset_media_focus_for_tests()


class _FakeAudioOutput(QObject):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.volume = 1.0
        self.muted = False

    def setVolume(self, v: float) -> None:  # noqa: N802
        self.volume = float(v)

    def setMuted(self, m: bool) -> None:  # noqa: N802
        self.muted = bool(m)


class _FakeMediaPlayer(QObject):
    MediaStatus = QMediaPlayer.MediaStatus
    PlaybackState = QMediaPlayer.PlaybackState
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)
    seekableChanged = Signal(bool)
    bufferProgressChanged = Signal(float)
    metaDataChanged = Signal()
    tracksChanged = Signal()

    created_hw_env_values: list[str | None] = []

    def __init__(self, parent: QObject | None = None, *, dur_ms: int = 1_800_000) -> None:
        super().__init__(parent)
        self.created_hw_env = os.environ.get(_HW_ENV_KEY)
        type(self).created_hw_env_values.append(self.created_hw_env)
        self.pos = 0
        self.dur = int(dur_ms)
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.sources: list[str] = []
        self.seeks: list[int] = []
        self.audio_out = None
        self.video_out = None

    def setAudioOutput(self, ao) -> None:  # noqa: N802
        self.audio_out = ao

    def setVideoOutput(self, vw) -> None:  # noqa: N802
        self.video_out = vw

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def duration(self) -> int:
        return self.dur

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))
        self.seeks.append(self.pos)

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self.rate = float(rate)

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

    def setSource(self, qurl) -> None:  # noqa: N802
        self.pos = 0
        u = qurl.toString()
        if u:
            self.sources.append(u)

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None

    def metaData(self):  # noqa: N802
        return SimpleNamespace()


def _sample_item(*, key: str = "f05-item|2026", title: str = "星海航道") -> CinemaItem:
    eps = tuple(
        PlayEpisode(f"第{i:02d}集", f"https://cdn.example.invalid/f05/ep{i}.m3u8", i - 1)
        for i in range(1, 4)
    )
    route = PlayRoute("主线", "src_main", "主源", eps, quality="1080P", latency_ms=70)
    return CinemaItem(
        key=key,
        title=title,
        source_id="src_main",
        source_name="主源",
        vod_id="16005",
        year="2026",
        category="科幻",
        remarks="3集全 · 1080P",
        routes=(route,),
    )


def _wire_stub_proxy(player, monkeypatch: pytest.MonkeyPatch) -> None:
    seq = [0]

    def _reg(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49970/stream/f05_{seq[0]}/index.m3u8?src={url}"

    monkeypatch.setattr(player._proxy, "register_stream", _reg)
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_kw: None)


# ==============================================================================
# 1. Soft-Decode HW-Env Restoration (Unset, Set, Exception Finally) & Generation Emit
# ==============================================================================
def test_sw_decode_retry_restores_hw_env_when_unset_set_and_on_exception(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui import audio_routing, music_player
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    monkeypatch.setattr(music_player, "multimedia", lambda: (_FakeMediaPlayer, _FakeAudioOutput))
    monkeypatch.setattr(audio_routing, "follow_default_audio_output", lambda *_a, **_kw: None)
    monkeypatch.setattr(audio_routing, "unfollow_default_audio_output", lambda *_a, **_kw: None)

    item = _sample_item()
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))

    # Case A: QT_FFMPEG_DECODING_HW_DEVICE_TYPES previously UNSET -> popped immediately after rebuild
    monkeypatch.delenv(_HW_ENV_KEY, raising=False)
    _FakeMediaPlayer.created_hw_env_values.clear()
    player = CinemaPlayerWidget(host)
    _wire_stub_proxy(player, monkeypatch)
    old_mp = _FakeMediaPlayer(player)
    player._mp = old_mp
    gens: list[int] = []
    player.playback_generation_changed.connect(gens.append)

    try:
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        gens.clear()
        _FakeMediaPlayer.created_hw_env_values.clear()
        gen_before = player._playback_generation

        assert player._attempt_software_decode_retry(reason="d3d11va failed", resume_ms=42_000) is True
        assert _HW_ENV_KEY not in os.environ
        assert _FakeMediaPlayer.created_hw_env_values == [""]
        assert player._mp is not old_mp
        assert isinstance(player._mp, _FakeMediaPlayer)
        assert player._playback_generation == gen_before + 1
        assert gens == [gen_before + 1]
    finally:
        player.shutdown()
        _flush_qt(qapp)

    # Case B: QT_FFMPEG_DECODING_HW_DEVICE_TYPES previously SET -> exact previous value restored
    monkeypatch.setenv(_HW_ENV_KEY, "d3d11va")
    _FakeMediaPlayer.created_hw_env_values.clear()
    player_b = CinemaPlayerWidget(host)
    _wire_stub_proxy(player_b, monkeypatch)
    old_mp_b = _FakeMediaPlayer(player_b)
    player_b._mp = old_mp_b
    try:
        assert player_b.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        _FakeMediaPlayer.created_hw_env_values.clear()
        assert player_b._attempt_software_decode_retry(reason="dxva2 failed", resume_ms=10_000) is True
        assert _FakeMediaPlayer.created_hw_env_values == [""]
        assert os.environ.get(_HW_ENV_KEY) == "d3d11va"
        assert player_b._mp is not old_mp_b
    finally:
        player_b.shutdown()
        _flush_qt(qapp)

    # Case C: Exception path inside _rebuild_media_player_for_sw_decode -> finally still restores env!
    for initial_val in (None, "cuda,d3d11va"):
        if initial_val is None:
            monkeypatch.delenv(_HW_ENV_KEY, raising=False)
        else:
            monkeypatch.setenv(_HW_ENV_KEY, initial_val)
        player_c = CinemaPlayerWidget(host)
        _wire_stub_proxy(player_c, monkeypatch)
        player_c._mp = _FakeMediaPlayer(player_c)
        observed_in_rebuild: list[str | None] = []

        def _boom():
            observed_in_rebuild.append(os.environ.get(_HW_ENV_KEY))
            raise RuntimeError("simulated decoder rebuild crash")

        monkeypatch.setattr(player_c, "_rebuild_media_player_for_sw_decode", _boom)
        try:
            assert player_c.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
            with pytest.raises(RuntimeError, match="simulated decoder rebuild crash"):
                player_c._attempt_software_decode_retry(reason="hevc main10", resume_ms=5_000)
            assert observed_in_rebuild == [""]
            if initial_val is None:
                assert _HW_ENV_KEY not in os.environ
            else:
                assert os.environ.get(_HW_ENV_KEY) == initial_val
        finally:
            player_c.shutdown()
            _flush_qt(qapp)


# ==============================================================================
# 2. JavdbPlayerWindow Disconnects Old _hooked_mp and Rebinds to Rebuilt MediaPlayer
# ==============================================================================
def test_javdb_player_window_disconnects_old_mp_and_rebinds_after_sw_decode_rebuild(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui import audio_routing, music_player
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow

    monkeypatch.setattr(music_player, "multimedia", lambda: (_FakeMediaPlayer, _FakeAudioOutput))
    monkeypatch.setattr(audio_routing, "follow_default_audio_output", lambda *_a, **_kw: None)
    monkeypatch.setattr(audio_routing, "unfollow_default_audio_output", lambda *_a, **_kw: None)
    monkeypatch.setenv(_HW_ENV_KEY, "d3d11va")

    win = JavdbPlayerWindow(lambda: None)
    old_mp = _FakeMediaPlayer(win.player, dur_ms=600_000)
    win.player._mp = old_mp
    _wire_stub_proxy(win.player, monkeypatch)

    item = CinemaItem(
        key="site_a:f05-101",
        title="DEMO-101 示例影片",
        source_id="site_a",
        source_name="示例线路",
        vod_id="f05-101",
        remarks="DEMO-101 · 60 分钟",
    )
    cand = JavdbStreamCandidate(
        url="https://cdn.example.invalid/f05/portal.m3u8",
        label="线路 1",
        kind="full",
        quality="1080p",
    )

    pos_hits: list[int] = []
    status_hits: list[object] = []
    state_hits: list[object] = []
    orig_on_pos = win._on_position
    orig_on_status = win._on_media_status
    orig_on_state = win._on_playback_state_changed

    def _spy_pos(ms: int) -> None:
        pos_hits.append(int(ms))
        orig_on_pos(ms)

    def _spy_status(st: object) -> None:
        status_hits.append(st)
        orig_on_status(st)

    def _spy_state(st: object) -> None:
        state_hits.append(st)
        orig_on_state(st)

    monkeypatch.setattr(win, "_on_position", _spy_pos)
    monkeypatch.setattr(win, "_on_media_status", _spy_status)
    monkeypatch.setattr(win, "_on_playback_state_changed", _spy_state)

    try:
        assert win.play(item, [cand], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win._hooked_mp is old_mp

        # Old mp initially drives JavdbPlayerWindow hooks
        pos_hits.clear()
        status_hits.clear()
        state_hits.clear()
        old_mp.positionChanged.emit(25_000)
        old_mp.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.LoadedMedia)
        old_mp.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)
        assert win._last_pos_ms == 25_000
        assert pos_hits == [25_000]
        assert status_hits == [QMediaPlayer.MediaStatus.LoadedMedia]
        assert state_hits == [QMediaPlayer.PlaybackState.PlayingState]

        # Trigger real SW-decode rebuild -> emits playback_generation_changed -> disconnects old_mp, binds new_mp
        assert win.player._attempt_software_decode_retry(reason="d3d11va failed", resume_ms=25_000) is True
        new_mp = win.player._mp
        assert new_mp is not None and new_mp is not old_mp
        assert os.environ.get(_HW_ENV_KEY) == "d3d11va"
        assert win._hooked_mp is new_mp
        pos_hits.clear()
        status_hits.clear()
        state_hits.clear()

        # Old mp signals MUST be fully disconnected (zero side effects!)
        old_mp.positionChanged.emit(99_000)
        old_mp.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
        old_mp.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PausedState)
        assert win._last_pos_ms == 25_000
        assert pos_hits == []
        assert status_hits == []
        assert state_hits == []

        # New mp signals MUST be active and bound!
        new_mp.positionChanged.emit(48_000)
        new_mp.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.BufferedMedia)
        new_mp.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PausedState)
        assert win._last_pos_ms == 48_000
        assert pos_hits == [48_000]
        assert status_hits == [QMediaPlayer.MediaStatus.BufferedMedia]
        assert state_hits == [QMediaPlayer.PlaybackState.PausedState]

        # After shutdown (before deferred deletion), playback_generation_changed & mp signals are disconnected
        win.shutdown()
        assert win._hooked_mp is None
        pos_hits.clear()
        status_hits.clear()
        state_hits.clear()
        win.player.playback_generation_changed.emit(999)
        new_mp.positionChanged.emit(77_000)
        new_mp.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.BufferedMedia)
        new_mp.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)
        assert win._hooked_mp is None
        assert win._last_pos_ms == 0
        assert pos_hits == []
        assert status_hits == []
        assert state_hits == []
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. time_lbl Integer-Second Dedup & _refresh_media_info Skip When Tech HUD Off
# ==============================================================================
def test_time_lbl_second_dedup_and_refresh_media_info_skip_when_hud_off(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _FakeMediaPlayer(player, dur_ms=600_000)
    player._mp = mp
    _wire_stub_proxy(player, monkeypatch)
    item = _sample_item()

    clock = SimpleNamespace(t=5000.0)
    monkeypatch.setattr(cp_mod.time, "monotonic", lambda: clock.t)

    try:
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(600_000)

        # Spy on time_lbl.setText
        time_sets: list[str] = []
        orig_set_text = player.time_lbl.setText
        monkeypatch.setattr(
            player.time_lbl,
            "setText",
            lambda s: (time_sets.append(str(s)), orig_set_text(s))[1],
        )

        # Sub-second ticks within 12s -> only ONE setText call!
        for pos in (12_050, 12_200, 12_550, 12_999):
            mp.pos = pos
            player._on_pos(pos)
        assert time_sets == ["00:12 / 10:00"]

        # Crossing into 13s -> updates once!
        mp.pos = 13_000
        player._on_pos(13_000)
        mp.pos = 13_850
        player._on_pos(13_850)
        assert time_sets == ["00:12 / 10:00", "00:13 / 10:00"]

        # Duration integer-second change also updates time_lbl
        player._dur_ms = 600_400  # still 600s -> no update
        player._on_pos(13_900)
        assert len(time_sets) == 2
        player._dur_ms = 601_000  # 601s -> updates!
        player._on_pos(13_950)
        assert time_sets[-1] == "00:13 / 10:01"

        # Now test _refresh_media_info & _proxy.stats lock polling skip when HUD off + resolution known
        refresh_calls: list[int] = []
        stats_calls: list[int] = []
        orig_refresh = player._refresh_media_info
        orig_stats = player._proxy.stats
        monkeypatch.setattr(
            player,
            "_refresh_media_info",
            lambda: (refresh_calls.append(1), orig_refresh())[1],
        )
        monkeypatch.setattr(
            player._proxy,
            "stats",
            lambda: (stats_calls.append(1), orig_stats())[1],
        )

        # HUD OFF + resolution known -> playback ticks & stall checks MUST skip _refresh_media_info()
        player._show_tech_hud = False
        player._video_res_hint = "1080P"
        player._last_hud_refresh = clock.t - 10.0
        clock.t += 3.0
        mp.pos = 14_500
        player._on_pos(14_500)
        player._check_mid_playback_stall()
        assert refresh_calls == []
        assert stats_calls == []

        # HUD OFF + resolution UNKNOWN -> ticks still poll to learn resolution
        player._video_res_hint = ""
        clock.t += 3.0
        mp.pos = 15_500
        player._on_pos(15_500)
        assert len(refresh_calls) == 1
        assert len(stats_calls) == 1

        # HUD ON + resolution known -> ticks poll normally for live HUD metrics
        player._show_tech_hud = True
        player._video_res_hint = "1080P"
        clock.t += 3.0
        mp.pos = 16_500
        player._on_pos(16_500)
        player._check_mid_playback_stall()
        assert len(refresh_calls) == 3
        assert len(stats_calls) == 3
    finally:
        monkeypatch.setattr(cp_mod.time, "monotonic", time.monotonic)
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. CinemaPlayerWindow Shortcut Alignment: C Caps at Max Rate, [/] = +/-100ms
# ==============================================================================
def test_cinema_player_window_key_c_caps_at_max_and_brackets_step_100ms(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    player._mp = _FakeMediaPlayer(player)
    _wire_stub_proxy(player, monkeypatch)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)

    ep_btn = QPushButton("第02集", win._watch_side)
    win._watch_side.body_layout().addWidget(ep_btn)

    try:
        win.resize(1200, 760)
        win.show()
        item = _sample_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        win.set_drawer_open(True)
        ep_btn.setFocus()
        qapp.processEvents()

        max_idx = len(player._RATES) - 1

        # Test both normal delegation AND fallback path in CinemaPlayerWindow._forward_player_key
        for force_fallback in (False, True):
            if force_fallback:
                monkeypatch.setattr(player, "_handle_player_key_press", lambda *_a, **_kw: False)

            # C steps up and CAPS at max rate (never wraps to 0.5x!)
            player._rate_idx = max_idx - 1
            QTest.keyClick(ep_btn, Qt.Key_C)
            qapp.processEvents()
            assert player._rate_idx == max_idx
            QTest.keyClick(ep_btn, Qt.Key_C)
            QTest.keyClick(ep_btn, Qt.Key_C)
            qapp.processEvents()
            assert player._rate_idx == max_idx
            assert player._RATES[player._rate_idx] == max(player._RATES)

            # Unmodified [ / ] adjust subtitle offset by +/-100ms (aligned with OSD & E10)
            player._sub_offset_ms = 0
            QTest.keyClick(ep_btn, Qt.Key_BracketLeft)
            qapp.processEvents()
            assert player._sub_offset_ms == -100
            QTest.keyClick(ep_btn, Qt.Key_BracketRight)
            qapp.processEvents()
            assert player._sub_offset_ms == 0
            QTest.keyClick(ep_btn, Qt.Key_BracketRight)
            qapp.processEvents()
            assert player._sub_offset_ms == 100

            # Shift + [ / ] still adjusts by +/-500ms
            QTest.keyClick(ep_btn, Qt.Key_BracketLeft, Qt.ShiftModifier)
            qapp.processEvents()
            assert player._sub_offset_ms == -400
            QTest.keyClick(ep_btn, Qt.Key_BracketRight, Qt.ShiftModifier)
            qapp.processEvents()
            assert player._sub_offset_ms == 100
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 5. skeleton_views Timer Visibility Governance (hideEvent / stop / Parent Hide)
# ==============================================================================
def test_skeleton_views_timers_run_only_while_visible_and_stop_on_hide_stop_parent_hide(
    qapp: QApplication,
) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    win = QWidget()
    win.resize(760, 480)
    stack = QStackedWidget(win)
    page0 = QWidget(stack)
    mid = QWidget(page0)
    page1 = QWidget(stack)
    skel = StudioSkeletonView(mid, preset=SKELETON_PRESETS[0], count=4)
    wave = WaveProgressStrip(mid, show_capsule=True, auto_collapse_ms=5000)

    QVBoxLayout(win).addWidget(stack)
    stack.addWidget(page0)
    stack.addWidget(page1)
    QVBoxLayout(page0).addWidget(mid)
    mid_lay = QVBoxLayout(mid)
    mid_lay.addWidget(wave)
    mid_lay.addWidget(skel)

    try:
        # While window is hidden: zero active timers even if set_wave_progress / _sync_motion_state called
        skel._sync_motion_state()
        wave.set_wave_progress(2, 16, 1, elapsed_ms=120)
        assert skel.timer.isActive() is False and skel.is_animating is False
        assert wave.timer.isActive() is False and wave.is_animating is False
        assert getattr(wave, "_og_var_anims", {}) == {}

        # Show window -> timers activate
        win.show()
        _flush_qt(qapp)
        assert skel.isVisible() is True and skel.timer.isActive() is True
        assert wave.isVisible() is True and wave.timer.isActive() is True

        # Explicit stop() immediately halts timers
        skel.stop()
        wave.stop()
        assert skel.timer.isActive() is False and skel.is_animating is False
        assert wave.timer.isActive() is False and wave.is_animating is False

        # Re-sync while visible resumes
        skel._sync_motion_state()
        wave._sync_motion_state()
        assert skel.timer.isActive() is True and wave.timer.isActive() is True

        # Direct hideEvent stops immediately (synchronously, before processEvents!)
        skel.hide()
        wave.hide()
        assert skel.timer.isActive() is False and skel.is_animating is False
        assert wave.timer.isActive() is False and wave.is_animating is False
        skel._sync_motion_state()
        assert skel.timer.isActive() is False

        # Re-show, then parent hide stops immediately
        skel.show()
        wave.show()
        _flush_qt(qapp)
        assert skel.timer.isActive() is True and wave.timer.isActive() is True
        mid.hide()
        assert skel.timer.isActive() is False and skel.is_animating is False
        assert wave.timer.isActive() is False and wave.is_animating is False

        # Re-show, then QStackedWidget page switch stops immediately
        mid.show()
        _flush_qt(qapp)
        assert skel.timer.isActive() is True and wave.timer.isActive() is True
        stack.setCurrentWidget(page1)
        assert skel.timer.isActive() is False and skel.is_animating is False
        assert wave.timer.isActive() is False and wave.is_animating is False
    finally:
        skel.shutdown()
        wave.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 6. DbGalleryOverlay Theme Re-Tint & Safe Signal Disconnect on Close / Destroy
# ==============================================================================
def test_db_gallery_retints_on_theme_changed_and_disconnects_on_close_and_destroy(
    qapp: QApplication,
) -> None:
    host = QWidget()
    host.resize(840, 560)
    host.show()
    _flush_qt(qapp)

    pix = QPixmap(320, 240)
    pix.fill(QColor(68, 102, 136))
    gallery = DbGalleryOverlay(host)
    try:
        studio_theme.apply("obsidian", app=qapp)
        assert gallery.open(["mem://0", "mem://1"], 0, lambda _u: pix, lambda _u: None) is True
        _flush_qt(qapp)

        dark_qss = gallery.styleSheet()
        dark_icon_img = gallery.close_btn.icon().pixmap(16, 16).toImage()
        assert not dark_icon_img.isNull()
        assert studio_theme.token("text").lower() in dark_qss.lower()

        # Switch theme -> DbGalleryOverlay re-tints icons and chrome from new theme tokens
        studio_theme.apply("alabaster", app=qapp)
        _flush_qt(qapp)

        light_qss = gallery.styleSheet()
        light_icon_img = gallery.close_btn.icon().pixmap(16, 16).toImage()
        assert not light_icon_img.isNull()
        assert light_qss != dark_qss
        assert studio_theme.token("accent_fg").lower() in light_qss.lower()
        assert light_icon_img != dark_icon_img

        # Closing via close() unbinds theme_changed so subsequent theme switches do not run _apply_theme
        apply_hits: list[int] = []
        orig_apply = gallery._apply_theme
        gallery._apply_theme = lambda *a, **kw: (apply_hits.append(1), orig_apply(*a, **kw))[1]  # type: ignore[method-assign]
        gallery.close()
        _flush_qt(qapp)
        assert gallery.is_open is False
        assert gallery._theme_unbind is None

        studio_theme.theme_changed.emit("obsidian")
        assert apply_hits == []

        # Re-opening rebinds theme_changed cleanly
        assert gallery.open(["mem://0"], 0, lambda _u: pix, lambda _u: None) is True
        assert gallery._theme_unbind is not None
        assert len(apply_hits) == 1
        studio_theme.theme_changed.emit("alabaster")
        assert len(apply_hits) == 2
    finally:
        gallery.shutdown()
        host.close()
        host.deleteLater()
        _flush_qt(qapp)

    # Emitting theme_changed after destroy/shutdown causes zero errors
    studio_theme.theme_changed.emit("obsidian")
    _flush_qt(qapp)


# ==============================================================================
# 7. F05 Static Hygiene Gate (0 Hex Literals, Tooltips <= 20, UTF-8 LF, Privacy Gate)
# ==============================================================================
def test_f05_edited_files_hygiene_zero_hex_tooltips_utf8_lf_and_privacy_gate() -> None:
    from tools import privacy_gate

    targets = [
        _REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player.py",
        _REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player_window.py",
        _REPO_ROOT / "cozone" / "gui" / "studio" / "javdb_player_window.py",
        _REPO_ROOT / "cozone" / "gui" / "studio" / "db_gallery.py",
        _REPO_ROOT / "cozone" / "gui" / "studio" / "skeleton_views.py",
        _REPO_ROOT / "tests" / "test_v160_f05_player_sw_fallback_timers.py",
    ]
    needles = privacy_gate.words()
    for fp in targets:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {fp.name}"
        assert b"\r" not in raw, f"CR/CRLF found in {fp.name}"
        src = raw.decode("utf-8")
        assert not _HEX_RE.search(src), f"Hardcoded hex literal in {fp.name}: {_HEX_RE.findall(src)}"
        if needles:
            assert not privacy_gate.hit(fp.name.encode("utf-8") + b"\n" + raw, needles), (
                f"privacy_gate hit in {fp.name}"
            )
        if fp.parent.name == "studio":
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "setToolTip"
                    and node.args
                    and isinstance(node.args[-1], ast.Constant)
                    and isinstance(node.args[-1].value, str)
                ):
                    compact = re.sub(r"\s+", "", node.args[-1].value)
                    assert len(compact) <= 20, (
                        f"{fp.name}:{node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"
                    )

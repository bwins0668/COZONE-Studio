"""COZONE Studio v1.1.0 S10: Standalone Widescreen Cinema Player 2.0 offline regression suite.

Covers:
1. Hover scrub timecode preview pill anti-clipping & zero handle overlap across windowed, fullscreen & 100%/150%/200% DPI.
2. Seamless stall / load-failure auto-failover (configurable ``stall_failover_ms``) restoring exact ``position_ms`` with
   bounded single-pass cycle protection & OSD feedback.
3. Per-series Intro/Outro skip memory (0-180s) in ``player_tools.py`` / ``CinemaPlayerWindow`` + auto-next episode chaining.
4. Synchronous watch-progress & prefs disk flush on ``CinemaPlayerWindow.closeEvent`` and ``shutdown()`` for 100% exact resume.
5. Win32 ``CREATE_NO_WINDOW (0x08000000)`` bitwise-OR enforcement across all ``ffmpeg``/``ffprobe`` subprocess calls.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QLinearGradient, QMouseEvent, QPainter, QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_store import CinemaStore
from cozone.core.settings import Settings
from cozone.gui.studio.theme import STUDIO_THEMES, build_studio_palette, mono_font, studio_theme

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CREATE_NO_WINDOW = 0x08000000


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _wait_until(app: QApplication, predicate, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert predicate()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.cinema_player_window",
        "cozone.gui.studio.page_cinema",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


class _FakeMediaPlayerV2(QObject):
    """In-memory deterministic QMediaPlayer double supporting status transitions & exact seek tracking."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)
    bufferProgressChanged = Signal(float)
    metaDataChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 3_600_000
        self.rate = 1.0
        self._has_video = True
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.sources: list[str] = []
        self.seeks: list[int] = []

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
        url_s = qurl.toString()
        if url_s:
            self.sources.append(url_s)

    def hasVideo(self) -> bool:  # noqa: N802
        return self._has_video

    def videoSink(self):  # noqa: N802
        return None


def _send_slider_hover(slider, x: float, y: float = 11.0) -> None:
    pt = QPointF(float(x), float(y))
    gpos = QPointF(slider.mapToGlobal(pt.toPoint()))
    ev = QMouseEvent(QEvent.MouseMove, pt, gpos, Qt.NoButton, Qt.NoButton, Qt.NoModifier)
    QApplication.sendEvent(slider, ev)


def _install_fake_player(player, monkeypatch: pytest.MonkeyPatch) -> _FakeMediaPlayerV2:
    mp = _FakeMediaPlayerV2(player)
    player._mp = mp
    seq = [0]

    def _fake_register(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49995/stream/s{seq[0]}/index.m3u8?src={url}"

    monkeypatch.setattr(player._proxy, "register_stream", _fake_register)
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)
    return mp


def _make_series_item(
    key: str = "s10-series|2026",
    title: str = "深空纪元",
    *,
    routes_spec: tuple[tuple[str, str, int], ...] = (
        ("主线A", "src_a", 320),
        ("慢备线B", "src_b", 640),
        ("快备线C", "src_c", 110),
    ),
    ep_count: int = 3,
) -> CinemaItem:
    routes = tuple(
        PlayRoute(
            name=r_name,
            source_id=r_src,
            source_name=r_name,
            quality="1080P",
            latency_ms=lat,
            episodes=tuple(
                PlayEpisode(f"第{i:02d}集", f"https://{r_src}.example.invalid/ep{i}.m3u8", i - 1)
                for i in range(1, ep_count + 1)
            ),
        )
        for r_name, r_src, lat in routes_spec
    )
    return CinemaItem(
        key=key,
        title=title,
        source_id=routes_spec[0][1],
        source_name=routes_spec[0][0],
        vod_id="11010",
        year="2026",
        category="科幻",
        remarks=f"{ep_count}集全 · 1080P",
        routes=routes,
    )


# ==============================================================================
# 1. Hover scrub timecode capsule geometry, zero handle overlap & DPI / screenshots
# ==============================================================================
def test_hover_scrub_bubble_inside_parent_no_handle_overlap_and_theme_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    prev_theme = studio_theme.preference or studio_theme.name
    shot_dir = Path(os.environ.get("S10_SHOTS") or (tmp_path / "screens"))
    shot_dir.mkdir(parents=True, exist_ok=True)

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    mp = _install_fake_player(player, monkeypatch)

    try:
        win.resize(1180, 720)
        win.show()
        item = _make_series_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player.set_series_skip_prefs(90, 120, announce=False)
        player._on_dur(5_400_000)
        mp.pos = 2_148_000
        player._on_pos(2_148_000)
        player.seek_slider.set_buffer_progress(0.58)
        win.set_title("深空纪元 · 第01集")
        qapp.processEvents()

        bubble = player._scrub_bubble
        assert bubble.parentWidget() is player

        # Check windowed (1180x720), compact min-size (760x480), fullscreen (1920x1080), and 100%/150%/200% DPI scales
        for mode_label, win_sz, fs_flag, font_scale in (
            ("widescreen-100dpi", (1180, 720), False, 1.0),
            ("compact-100dpi", (760, 480), False, 1.0),
            ("widescreen-150dpi", (1180, 720), False, 1.5),
            ("widescreen-200dpi", (1180, 720), False, 2.0),
            ("fullscreen-150dpi", (1920, 1080), True, 1.5),
        ):
            player.set_fullscreen_state(fs_flag)
            win.set_fullscreen(fs_flag)
            win.resize(*win_sz)
            scaled_font = mono_font(round(8.8 * font_scale, 2), bold=True)
            bubble.setFont(scaled_font)
            player._scrub_bubble_popup.setFont(scaled_font)
            qapp.processEvents()

            sw = player.seek_slider.width()
            assert sw >= 200, mode_label
            handle_rect = player.seek_handle_rect()
            handle_x_in_slider = player.seek_slider.mapFrom(player, handle_rect.center()).x()

            for hx in (0, handle_x_in_slider, sw // 2, sw):
                _send_slider_hover(player.seek_slider, hx)
                qapp.processEvents()

                b_geo = bubble.geometry()
                h_rect = player.seek_handle_rect()
                ctrl_geo = player._ctrl_bar.geometry()
                stage_geo = player._stage_stack.geometry()

                assert bubble.isVisible() is True, f"{mode_label} x={hx}"
                assert player.rect().contains(b_geo), f"{mode_label} bubble {b_geo} outside player {player.rect()}"
                assert stage_geo.left() <= b_geo.left() and b_geo.right() <= stage_geo.right(), (
                    f"{mode_label} bubble {b_geo} escaped stage horizontal bounds {stage_geo}"
                )
                assert not b_geo.intersects(h_rect), f"{mode_label} bubble {b_geo} overlapped handle {h_rect}"
                assert b_geo.bottom() < h_rect.top(), f"{mode_label} bubble bottom {b_geo.bottom()} >= handle top {h_rect.top()}"
                assert not b_geo.intersects(ctrl_geo), f"{mode_label} bubble {b_geo} clipped by ctrl_bar {ctrl_geo}"
                assert b_geo.width() >= bubble.fontMetrics().horizontalAdvance(bubble.text()) + 12, mode_label
                assert b_geo.height() >= bubble.fontMetrics().height() + 8, mode_label

        # Desktop floating popup parity check: opaque crisp rounded capsule painting under WA_TranslucentBackground
        player.set_fullscreen_state(False)
        win.set_fullscreen(False)
        win.resize(1180, 720)
        player.apply_theme()
        qapp.processEvents()

        monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
        _send_slider_hover(player.seek_slider, player.seek_slider.width() // 2)
        qapp.processEvents()
        assert player._scrub_bubble_popup.isVisible() is True
        pop_img = player._scrub_bubble_popup.grab().toImage()
        center_px = pop_img.pixelColor(pop_img.width() // 2, pop_img.height() // 2)
        assert center_px.alpha() >= 240
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

        # Render dark (obsidian) & light (alabaster) standalone CinemaPlayerWindow screenshots with active hover pill
        for th_name, out_name in (
            ("obsidian", "S10_player_obsidian.png"),
            ("alabaster", "S10_player_alabaster.png"),
        ):
            studio_theme.apply(th_name, app=qapp)
            qapp.setPalette(build_studio_palette(th_name, accent_key=studio_theme.accent_key))
            win.apply_theme()
            player.apply_theme()
            qapp.processEvents()

            # Paint a clean 16:9 theater stage preview frame on the placeholder stage for clear visual verification
            st_size = player._stage_stack.size()
            canvas = QImage(max(320, st_size.width()), max(180, st_size.height()), QImage.Format_ARGB32)
            p = QPainter(canvas)
            p.setRenderHint(QPainter.Antialiasing, True)
            grad = QLinearGradient(0, 0, canvas.width(), canvas.height())
            if studio_theme.is_dark:
                grad.setColorAt(0.0, QColor("#11131a"))
                grad.setColorAt(0.55, QColor("#1b2232"))
                grad.setColorAt(1.0, QColor("#0d0f14"))
                fg_col = QColor("#f4f4f6")
                sub_col = QColor("#a1a1aa")
            else:
                grad.setColorAt(0.0, QColor("#eef2f8"))
                grad.setColorAt(0.55, QColor("#dce5f2"))
                grad.setColorAt(1.0, QColor("#f5f7fb"))
                fg_col = QColor("#18181b")
                sub_col = QColor("#52525b")
            p.fillRect(canvas.rect(), grad)
            p.setPen(fg_col)
            p.setFont(mono_font(16.0, bold=True))
            p.drawText(canvas.rect().adjusted(0, -18, 0, -18), Qt.AlignCenter, "深空纪元 · 第01集  [1080P · 主线A]")
            p.setPen(sub_col)
            p.setFont(mono_font(10.5, bold=False))
            p.drawText(canvas.rect().adjusted(0, 26, 0, 26), Qt.AlignCenter, "00:35:48 / 01:30:00  ·  悬停时间预览防遮挡验证")
            p.end()
            player._placeholder.setPixmap(QPixmap.fromImage(canvas))
            player._stage_stack.setCurrentWidget(player._placeholder)

            hover_x = int(player.seek_slider.width() * 0.42)
            _send_slider_hover(player.seek_slider, hover_x)
            qapp.processEvents()

            assert bubble.isVisible() is True
            assert player.rect().contains(bubble.geometry())
            assert not bubble.geometry().intersects(player.seek_handle_rect())

            out_fp = shot_dir / out_name
            assert win.grab().save(str(out_fp), "PNG")
            assert out_fp.is_file() and out_fp.stat().st_size > 8192

        for th_name in STUDIO_THEMES:
            studio_theme.apply(th_name, app=qapp)
            qapp.processEvents()
            assert studio_theme.token("surface3").lower() in bubble.styleSheet().lower()
    finally:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        win.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)


# ==============================================================================
# 2. Seamless Stall / Load-Timeout Auto-Failover restoring exact position_ms
# ==============================================================================
def test_seamless_stall_auto_failover_switches_to_fastest_route_restores_pos_and_bounds_retries(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core import live_ffmpeg_bridge
    from cozone.gui.studio.cinema_player import DEFAULT_STALL_FAILOVER_MS, CinemaPlayerWidget

    monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "")
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))

    # Default threshold is 4500ms and supports runtime/constructor test injection
    default_p = CinemaPlayerWidget(host)
    assert default_p.stall_failover_ms == DEFAULT_STALL_FAILOVER_MS == 4500
    default_p.shutdown()

    player = CinemaPlayerWidget(host, stall_failover_ms=80)
    assert player.stall_failover_ms == 80
    mp = _install_fake_player(player, monkeypatch)

    try:
        item = _make_series_item(
            routes_spec=(
                ("主线A", "src_a", 350),
                ("慢备线B", "src_b", 620),
                ("快备线C", "src_c", 95),
            )
        )
        # 1. Start on 主线A, play to 73,450ms, then enter non-paused buffering stall > 80ms
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(2_400_000)
        mp.pos = 73_450
        player._on_pos(73_450)
        assert player.last_valid_position_ms() == 73_450

        # Paused state MUST NOT trigger false stall failover
        player.toggle_play()
        assert player.is_playing() is False
        time.sleep(0.14)
        qapp.processEvents()
        assert player._cur_route == item.routes[0]

        # Resume playing, then simulate non-paused BufferingMedia stall
        player.toggle_play()
        assert player.is_playing() is True
        player._on_media_status(QMediaPlayer.MediaStatus.BufferingMedia)
        _wait_until(qapp, lambda: player._cur_route == item.routes[2], timeout_s=1.5)

        # Must pick fastest untried backup route 快备线C (95ms < 620ms) & display OSD message
        assert player._cur_route.name == "快备线C"
        assert player._last_osd_text == "当前线路卡顿，已自动切换至「快备线C」续播"
        assert player.current_position_ms() == 73_450

        # Once 快备线C signals LoadedMedia/BufferedMedia, player automatically seeks back to 73,450ms!
        mp.seeks.clear()
        mp.dur = 2_400_000
        player._on_media_status(QMediaPlayer.MediaStatus.BufferedMedia)
        assert 73_450 in mp.seeks
        assert mp.position() == 73_450
        assert player.current_position_ms() == 73_450

        # 2. Cycle protection: if 快备线C and 慢备线B also fail, each backup route is tried at most ONCE
        tried_order: list[str] = [item.routes[0].name, player._cur_route.name]

        orig_play = player.play_episode

        def _spy_play(it, rt, ep, **kw):
            tried_order.append(rt.name)
            return orig_play(it, rt, ep, **kw)

        monkeypatch.setattr(player, "play_episode", _spy_play)

        # 快备线C stalls/fails at 88,200ms -> switches once to remaining untried 慢备线B at 88,200ms
        mp.pos = 88_200
        player._on_pos(88_200)
        player._on_error(object(), "upstream reset")
        assert player._cur_route.name == "慢备线B"
        assert player._last_osd_text == "当前线路卡顿，已自动切换至「慢备线B」续播"
        player._on_media_status(QMediaPlayer.MediaStatus.LoadedMedia)
        assert mp.position() == 88_200

        # 慢备线B also fails -> NO untried backup routes remain -> stops finitely without re-trying 主线A or 快备线C!
        count_before = len(tried_order)
        player._on_error(object(), "all routes exhausted")
        assert len(tried_order) == count_before
        assert tried_order == ["主线A", "快备线C", "慢备线B"]
        assert not player._buffer_stall_timer.isActive()
        assert not player._stall_timer.isActive()
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. Per-Series Intro/Outro Skip Memory (0-180s) & Auto-Next Episode Chaining
# ==============================================================================
def test_intro_outro_skip_memory_and_auto_next_episode_chaining(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow
    from cozone.gui.studio.player_tools import IntroOutroMemory, PlayerToolsPanel

    # 1. Unit verification of IntroOutroMemory & PlayerToolsPanel (0..180s clamping + atomic disk persistence)
    skip_fp = tmp_path / "skip_mem.json"
    mem = IntroOutroMemory(storage_path=skip_fp)
    panel = PlayerToolsPanel(intro_outro=mem, series_key="series:alpha")
    try:
        panel.set_skip_timings(240, -20)  # clamped to (180, 0)
        assert mem.get("series:alpha") == (180, 0)
        assert panel.intro_spin.value() == 180
        assert panel.outro_spin.value() == 0

        panel.intro_spin.setValue(45)
        panel.outro_spin.setValue(50)
        assert mem.get("series:alpha") == (45, 50)
        assert skip_fp.is_file()

        # Series B is isolated from Series A
        panel.set_series_key("series:beta")
        assert panel.skip_timings() == (0, 0)
        assert panel.intro_spin.value() == 0

        # Reloading IntroOutroMemory from disk restores Series A's (45, 50)
        mem_reloaded = IntroOutroMemory(storage_path=skip_fp)
        assert mem_reloaded.get("series:alpha") == (45, 50)
        assert mem_reloaded.get("series:beta") == (0, 0)
        mem_reloaded.shutdown()
    finally:
        panel.shutdown()
        mem.shutdown()

    # 2. End-to-end Episode 1 -> Outro Skip -> Episode 2 (auto skips intro!) -> EndOfMedia -> Episode 3 (auto skips intro!)
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "win_state")
    player = win.player
    mp = _install_fake_player(player, monkeypatch)

    try:
        series_a = _make_series_item(key="series-a|2026", title="星河舰队", ep_count=3)
        series_b = _make_series_item(key="series-b|2026", title="另一部剧", ep_count=2)

        assert player.play_episode(series_a, series_a.routes[0], series_a.routes[0].episodes[0]) is True
        # Configure single-series skip via CinemaPlayerWindow drawer controls: intro=35s, outro=40s
        win.skip_intro_spin.setValue(35)
        win.skip_outro_spin.setValue(40)
        assert player.get_series_skip_prefs() == (35, 40)

        # Episode 1 loads (600s total) -> immediately skips 35s intro!
        mp.dur = 600_000
        player._on_dur(600_000)
        player._on_media_status(QMediaPlayer.MediaStatus.BufferedMedia)
        assert mp.position() == 35_000

        # Episode 1 reaches outro threshold (600,000 - 40,000 = 560,000ms) -> auto-plays Episode 2!
        mp.pos = 560_000
        player._on_pos(560_000)
        assert player._cur_episode.name == "第02集"

        # Episode 2 buffers -> automatically skips Episode 2's 35s intro!
        mp.dur = 600_000
        player._on_dur(600_000)
        player._on_media_status(QMediaPlayer.MediaStatus.BufferedMedia)
        assert mp.position() == 35_000

        # Disable outro skip on Episode 2 (intro=35s, outro=0s) and let natural EndOfMedia fire -> auto-plays Episode 3 & skips intro!
        win.skip_outro_spin.setValue(0)
        mp.pos = 599_000
        player._on_pos(599_000)
        player._on_media_status(QMediaPlayer.MediaStatus.EndOfMedia)
        assert player._cur_episode.name == "第03集"

        mp.dur = 600_000
        player._on_dur(600_000)
        player._on_media_status(QMediaPlayer.MediaStatus.BufferedMedia)
        assert mp.position() == 35_000

        # Switching to a different series B resets active skip to (0, 0), while switching back to A restores (35, 0)
        assert player.play_episode(series_b, series_b.routes[0], series_b.routes[0].episodes[0]) is True
        assert (player._skip_intro_sec, player._skip_outro_sec) == (0, 0)
        assert (win.skip_intro_spin.value(), win.skip_outro_spin.value()) == (0, 0)

        assert player.play_episode(series_a, series_a.routes[0], series_a.routes[0].episodes[0]) is True
        assert (player._skip_intro_sec, player._skip_outro_sec) == (35, 0)
        assert (win.skip_intro_spin.value(), win.skip_outro_spin.value()) == (35, 0)
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. CinemaPlayerWindow closeEvent / shutdown immediate disk flush & exact resume
# ==============================================================================
def test_cinema_player_window_close_and_shutdown_flush_exact_resume_position(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import page_cinema as pc_mod
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow
    from cozone.gui.studio.page_cinema import CinemaHubPage

    # Part A: Standalone CinemaPlayerWindow.close() flushes immediately before 5s _save_timer ticks
    state_dir = tmp_path / "standalone_state"
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=state_dir)
    mp = _install_fake_player(win.player, monkeypatch)
    item = _make_series_item(key="close-flush-1|2026", title="追光者")

    try:
        win.show()
        assert win.player.play_episode(item, item.routes[0], item.routes[0].episodes[1]) is True
        win.player._save_timer.stop()  # Guarantee periodic 5s timer never fires
        mp.dur = 2_700_000
        win.player._on_dur(2_700_000)
        mp.pos = 148_920  # Exact millisecond position right before user clicks window [X]
        win.close()
        qapp.processEvents()

        check_store = CinemaStore(state_dir)
        try:
            saved = check_store.get_progress(item.key)
            assert saved is not None
            assert saved.position_ms == 148_920
            assert saved.duration_ms == 2_700_000
            assert saved.episode_index == 1
            assert saved.episode_name == "第02集"
        finally:
            check_store.close()
    finally:
        win.shutdown()

    # Part B: CinemaPlayerWindow.shutdown() without prior close() also flushes exact position synchronously
    state_dir2 = tmp_path / "shutdown_state"
    win2 = CinemaPlayerWindow(host, base_dir=state_dir2)
    mp2 = _install_fake_player(win2.player, monkeypatch)
    item2 = _make_series_item(key="shutdown-flush-2|2026", title="破晓之城")
    assert win2.player.play_episode(item2, item2.routes[0], item2.routes[0].episodes[2]) is True
    win2.player._save_timer.stop()
    mp2.dur = 1_800_000
    win2.player._on_dur(1_800_000)
    mp2.pos = 96_340
    win2.shutdown()

    check_store2 = CinemaStore(state_dir2)
    try:
        saved2 = check_store2.get_progress(item2.key)
        assert saved2 is not None
        assert saved2.position_ms == 96_340
        assert saved2.episode_index == 2
        assert saved2.episode_name == "第03集"
    finally:
        check_store2.close()

    # Part C: CinemaHubPage + CinemaPlayerWindow close -> immediate click on History resumes 100% at exact ms
    monkeypatch.setattr(pc_mod, "verify_stream_url", lambda *_a, **_kw: True)
    page = CinemaHubPage(host)
    page._init_load_timer.stop()
    monkeypatch.setattr(page, "_hydrate_full_routes_async", lambda _it: None)
    monkeypatch.setattr(page, "_cross_match_current", lambda **_kw: None)
    monkeypatch.setattr(page, "_enrich_watch_meta_async", lambda _it: None)
    mp_hub = _install_fake_player(page.player, monkeypatch)

    try:
        item3 = _make_series_item(key="hub-resume-3|2026", title="银河漫游")
        page.open_item(item3, auto_play=True)
        _wait_until(qapp, lambda: page.player._cur_item is not None and page.player._cur_item.key == item3.key)
        page.player._save_timer.stop()
        mp_hub.dur = 3_000_000
        page.player._on_dur(3_000_000)
        mp_hub.pos = 215_750

        # Close standalone player window -> must flush 215,750ms synchronously before stop_playback resets mp
        page._player_win.close()
        qapp.processEvents()

        hist_entry = page._store.get_progress(item3.key)
        assert hist_entry is not None
        assert hist_entry.position_ms == 215_750

        # Immediately click history resume -> starts Episode 1 with exact resume_ms=215,750 & seeks on BufferedMedia
        mp_hub.seeks.clear()
        page._resume_history_entry(hist_entry)
        qapp.processEvents()
        assert page.player._pending_seek_ms == 215_750
        mp_hub.dur = 3_000_000
        page.player._on_media_status(QMediaPlayer.MediaStatus.BufferedMedia)
        assert mp_hub.position() == 215_750
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 5. Windows CREATE_NO_WINDOW (0x08000000) subprocess enforcement
# ==============================================================================
def test_win32_subprocesses_in_cinema_player_always_carry_create_no_window(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio.cinema_player import (
        CREATE_NO_WINDOW_FLAG,
        CinemaPlayerWidget,
        _win32_creationflags,
        probe_media_stream_info,
    )

    assert CREATE_NO_WINDOW_FLAG == _CREATE_NO_WINDOW == 0x08000000

    # 1. Static AST audit: every direct subprocess.run / subprocess.Popen in cinema_player.py must pass creationflags
    src = (_REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    subproc_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
        and node.func.attr in {"run", "Popen", "call", "check_call", "check_output"}
    ]
    assert len(subproc_calls) >= 2
    for call in subproc_calls:
        has_cflags = any(
            kw.arg == "creationflags" or kw.arg is None  # **kwargs from _run_media_subprocess / _popen_media_subprocess
            for kw in call.keywords
        )
        assert has_cflags, f"subprocess.{call.func.attr} at line {call.lineno} missing creationflags"

    # 2. Runtime Win32 bitwise-OR verification for ffprobe, ffmpeg fallback & external player Popen
    monkeypatch.setattr(cp_mod.sys, "platform", "win32")
    assert (_win32_creationflags(0) & _CREATE_NO_WINDOW) == _CREATE_NO_WINDOW
    # Bitwise-OR MUST preserve existing flags (e.g. CREATE_NEW_PROCESS_GROUP = 0x200)
    assert _win32_creationflags(0x00000200) == (0x00000200 | _CREATE_NO_WINDOW)

    recorded_runs: list[tuple[list[str], dict[str, object]]] = []
    recorded_popens: list[tuple[list[str], dict[str, object]]] = []

    def _fake_run(cmd, **kwargs):
        recorded_runs.append((list(cmd), dict(kwargs)))
        if "ffprobe" in str(cmd[0]).lower():
            stdout = '{"streams":[{"codec_type":"video","codec_name":"h264","width":1920,"height":1080}],"format":{"duration":"125.4"}}'
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="Stream #0:0: Video: hevc, yuv420p, 3840x2160, 25 fps",
        )

    class _DummyProc:
        pass

    def _fake_popen(cmd, **kwargs):
        recorded_popens.append((list(cmd), dict(kwargs)))
        return _DummyProc()

    monkeypatch.setattr(cp_mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(cp_mod.subprocess, "Popen", _fake_popen)

    # ffprobe path with extra flag 0x200 -> bitwise-ORs CREATE_NO_WINDOW
    info_probe = probe_media_stream_info(
        "file:///D:/demo.mp4",
        ffprobe_exe="D:/bin/ffprobe.exe",
        creationflags=0x00000200,
    )
    assert info_probe["codec"] == "h264"
    assert info_probe["width"] == 1920 and info_probe["height"] == 1080
    assert info_probe["duration_ms"] == 125_400
    assert (int(recorded_runs[-1][1]["creationflags"]) & _CREATE_NO_WINDOW) == _CREATE_NO_WINDOW
    assert (int(recorded_runs[-1][1]["creationflags"]) & 0x00000200) == 0x00000200

    # ffmpeg fallback path when ffprobe_exe=""
    player = CinemaPlayerWidget(None)
    try:
        player._cur_proxy_url = "http://127.0.0.1:49995/stream/s1/index.m3u8"
        monkeypatch.setattr(cp_mod, "resolve_ffprobe_exe", lambda: "")
        from cozone.core import live_ffmpeg_bridge

        monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "D:/bin/ffmpeg.exe")
        info_ff = player.probe_stream_metadata()
        assert info_ff["codec"] == "hevc"
        assert info_ff["width"] == 3840 and info_ff["height"] == 2160
        assert (int(recorded_runs[-1][1]["creationflags"]) & _CREATE_NO_WINDOW) == _CREATE_NO_WINDOW

        # Popen path also carries CREATE_NO_WINDOW
        monkeypatch.setattr(cp_mod, "find_external_video_player", lambda: ("MPV", "D:/bin/mpv.exe"))
        player._open_in_external_player()
        assert len(recorded_popens) == 1
        assert (int(recorded_popens[-1][1]["creationflags"]) & _CREATE_NO_WINDOW) == _CREATE_NO_WINDOW
    finally:
        player.shutdown()
        _flush_qt(qapp)

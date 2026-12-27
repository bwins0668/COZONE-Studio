"""COZONE Studio v1.5.0 E10: CinemaPlayerWidget 85% Prewarm, 5s Cancellable Countdown,
S Native-Frame Clipboard Shot, 5-Mode Zero-Reparent Aspect Viewport, Fine Subtitle & Audio
-itsoffset Sync, and Fullscreen Edge Zero-Defect Verification.

Strictly 100% offline: all state lives under ``tmp_path`` and zero external network calls occur.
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

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QMargins, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage, QKeyEvent, QLinearGradient, QPainter, QPalette, QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_subtitles import SubtitleCue, SubtitleTrack
from cozone.core.settings import Settings
from cozone.gui.studio.theme import STUDIO_THEMES, build_studio_palette, mono_font, studio_theme

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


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


def _wcag_contrast(fg: QColor | str, bg: QColor | str) -> float:
    def _lin(ch: int) -> float:
        c = ch / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    def _lum(col: QColor) -> float:
        return 0.2126 * _lin(col.red()) + 0.7152 * _lin(col.green()) + 0.0722 * _lin(col.blue())

    c1 = QColor(fg) if isinstance(fg, str) else QColor(fg)
    c2 = QColor(bg) if isinstance(bg, str) else QColor(bg)
    l1, l2 = _lum(c1), _lum(c2)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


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
    for mod_name in ("cozone.gui.studio.cinema_player", "cozone.gui.studio.cinema_player_window"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


class _FakeMpE10(QObject):
    """Deterministic QMediaPlayer test double."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)
    bufferProgressChanged = Signal(float)
    metaDataChanged = Signal()
    tracksChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 2_700_000
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.seeks: list[int] = []
        self.sources: list[str] = []
        self._sink = None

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
        self.sources.append(qurl.toString())

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return self._sink

    def setVideoSink(self, sink) -> None:  # noqa: N802
        self._sink = sink

    def setVideoOutput(self, _widget) -> None:  # noqa: N802
        return None


class _FakeVideoChild(QWidget):
    """Mock QVideoWidget tracking aspect ratio mode and parent-change events."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.aspect_ratio_mode = Qt.KeepAspectRatio
        self.parent_changes = 0
        self._widget_sink = SimpleNamespace(setVideoFrame=lambda _f: None)

    def setAspectRatioMode(self, mode) -> None:  # noqa: N802
        self.aspect_ratio_mode = mode

    def videoSink(self):  # noqa: N802
        return self._widget_sink

    def changeEvent(self, event) -> None:  # noqa: N802
        if event.type() in (QEvent.ParentChange, QEvent.ParentAboutToChange):
            self.parent_changes += 1
        super().changeEvent(event)


def _make_item(key: str = "e10-series|2026", title: str = "银河边界", ep_count: int = 4) -> CinemaItem:
    eps = tuple(
        PlayEpisode(f"第{i:02d}集", f"https://cdn.example.invalid/{key}/ep{i}.m3u8", i - 1)
        for i in range(1, ep_count + 1)
    )
    route = PlayRoute("主线A", "src_a", "主源A", eps, quality="1080P", latency_ms=80)
    return CinemaItem(
        key=key,
        title=title,
        source_id="src_a",
        source_name="主源A",
        vod_id="15010",
        year="2026",
        category="科幻",
        remarks=f"{ep_count}集全 · 1080P",
        routes=(route,),
    )


def _wire_fake_player(player, monkeypatch: pytest.MonkeyPatch) -> _FakeMpE10:
    mp = _FakeMpE10(player)
    player._mp = mp
    seq = [0]

    def _reg(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49980/stream/e10_{seq[0]}/index.m3u8?src={url}"

    def _prewarm(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49980/stream/e10_pw_{seq[0]}/index.m3u8?src={url}"

    monkeypatch.setattr(player._proxy, "register_stream", _reg)
    monkeypatch.setattr(player._proxy, "prewarm_next_stream", _prewarm)
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)
    return mp


# ==============================================================================
# 1. 85% / 60s Prewarm Trigger & 600s TTL Reuse
# ==============================================================================
def test_85_percent_and_60s_prewarm_trigger_and_600s_ttl(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import cinema_player as cp_mod
    from cozone.gui.studio.cinema_player import (
        NEXT_EPISODE_PREFETCH_RATIO,
        NEXT_EPISODE_PREFETCH_TTL_S,
        NEXT_EPISODE_PREFETCH_WINDOW_MS,
        CinemaPlayerWidget,
    )

    assert NEXT_EPISODE_PREFETCH_RATIO == pytest.approx(0.85)
    assert NEXT_EPISODE_PREFETCH_WINDOW_MS == 60_000
    assert NEXT_EPISODE_PREFETCH_TTL_S == pytest.approx(600.0)

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _wire_fake_player(player, monkeypatch)
    prewarm_signals: list[int] = []
    player.prewarm_next_requested.connect(lambda: prewarm_signals.append(1))
    item = _make_item()

    try:
        # A. 45-minute episode (2,700,000 ms): triggers at 85% = 2,295,000 ms (405s remaining), NOT at 84%!
        clock = SimpleNamespace(t=10_000.0)
        monkeypatch.setattr(cp_mod.time, "monotonic", lambda: clock.t)

        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(2_700_000)

        mp.pos = 2_268_000  # 84.0% (< 85%, 432s > 60s) -> must NOT prewarm
        player._on_pos(2_268_000)
        qapp.processEvents()
        assert prewarm_signals == []
        assert player.prewarmed_next_info()["proxy_url"] == ""

        mp.pos = 2_295_000  # Exact 85.0% -> MUST trigger prewarm!
        player._on_pos(2_295_000)
        _wait_until(qapp, lambda: bool(player.prewarmed_next_info()["proxy_url"]), timeout_s=2.0)
        assert len(prewarm_signals) == 1
        ep2_prewarmed = str(player.prewarmed_next_info()["proxy_url"])
        assert ep2_prewarmed.startswith("http://127.0.0.1:")

        # 405s later (> old 180s TTL, < new 600s TTL): Ep2 prewarmed stream is STILL fresh & reused!
        clock.t += 405.0
        reg_calls = [0]
        orig_reg = player._proxy.register_stream
        monkeypatch.setattr(
            player._proxy,
            "register_stream",
            lambda *a, **kw: (reg_calls.__setitem__(0, reg_calls[0] + 1), orig_reg(*a, **kw))[1],
        )
        player._on_media_status(QMediaPlayer.MediaStatus.EndOfMedia)
        assert player._cur_episode.name == "第02集"
        assert player._cur_proxy_url == ep2_prewarmed
        assert reg_calls[0] == 0

        # B. Short 3-minute episode (180,000 ms): triggers at <= 60s remaining (120,000 ms = 66.7% < 85%)
        monkeypatch.setattr(player._proxy, "register_stream", orig_reg)
        prewarm_signals.clear()
        player._on_dur(180_000)

        mp.pos = 115_000  # 65s remaining, 63.9% -> NOT yet
        player._on_pos(115_000)
        qapp.processEvents()
        assert prewarm_signals == []

        mp.pos = 120_000  # 60s remaining -> triggers prewarm!
        player._on_pos(120_000)
        _wait_until(qapp, lambda: bool(player.prewarmed_next_info()["proxy_url"]), timeout_s=2.0)
        assert len(prewarm_signals) == 1

        # C. Outro skip (outro=90s on 600s -> eff_end=510s -> 85% = 433.5s)
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[2]) is True
        prewarm_signals.clear()
        player.set_series_skip_prefs(0, 90, announce=False)
        player._on_dur(600_000)

        mp.pos = 430_000  # 84.3% of 510s, 80s left -> NOT yet
        player._on_pos(430_000)
        qapp.processEvents()
        assert prewarm_signals == []

        mp.pos = 433_500  # 85.0% of 510s -> triggers prewarm for Ep4!
        player._on_pos(433_500)
        _wait_until(qapp, lambda: bool(player.prewarmed_next_info()["proxy_url"]), timeout_s=2.0)
        assert len(prewarm_signals) == 1
    finally:
        monkeypatch.setattr(cp_mod.time, "monotonic", time.monotonic)
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. Full 5s Cancellable Auto-Next Countdown (5..1, Esc / Seek / Click, Per-Episode)
# ==============================================================================
def test_5s_cancellable_auto_next_countdown_esc_seek_click_and_global_setting_preserved(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _wire_fake_player(player, monkeypatch)
    item = _make_item()

    try:
        player.resize(1100, 680)
        player.show()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(600_000)

        # Enter final 5 seconds -> starts 5..1 countdown with [立即播放 (N)] and [取消连播 (Esc)]
        mp.pos = 595_000
        player._on_pos(595_000)
        qapp.processEvents()
        assert player.is_next_countdown_active() is True
        assert player._next_countdown_timer.isActive() is True
        assert player._next_countdown_timer.interval() == 1000
        assert player._next_banner.isHidden() is False
        assert "5 秒后自动连播" in player._next_banner_lbl.text()
        assert "第02集" in player._next_banner_lbl.text()
        assert player._next_banner_go_btn.text() == "立即播放 (N)"
        assert player._next_banner_cancel_btn.text() == "取消连播 (Esc)"

        # Countdown ticks cleanly 5 -> 4 -> 3 -> 2 -> 1 -> advances to Ep2 on 0!
        for expected in (4, 3, 2, 1):
            player._on_next_countdown_tick()
            assert player._next_countdown_remaining == expected
            assert f"{expected} 秒后自动连播" in player._next_banner_lbl.text()
        player._on_next_countdown_tick()
        assert player._cur_episode.name == "第02集"
        assert player.is_next_countdown_active() is False

        # Test Esc in fullscreen: FIRST Esc cancels countdown for Ep2 ONLY (does NOT exit fullscreen or mutate _auto_next!)
        player._on_dur(600_000)
        player.set_fullscreen_state(True)
        qapp.processEvents()
        mp.pos = 595_000
        player._on_pos(595_000)
        qapp.processEvents()
        assert player.is_next_countdown_active() is True
        assert player._root_lay.indexOf(player._next_banner) == -1
        assert player._next_banner.isHidden() is False

        player.setFocus()
        QTest.keyClick(player, Qt.Key_Escape)
        qapp.processEvents()
        assert player.is_next_countdown_active() is False
        assert player._next_banner.isHidden() is True
        assert player.is_fullscreen is True  # First Esc only cancelled countdown!
        assert player._auto_next is True  # Global auto-next setting NEVER mutated!
        assert player._cancelled_auto_next_ep is not None

        # Reaching EndOfMedia on cancelled Ep2 must NOT auto-advance!
        player._on_media_status(QMediaPlayer.MediaStatus.EndOfMedia)
        assert player._cur_episode.name == "第02集"
        assert player._auto_next is True

        # Second Esc now exits fullscreen cleanly
        QTest.keyClick(player, Qt.Key_Escape)
        qapp.processEvents()
        assert player.is_fullscreen is False

        # Switching to Ep3 clears per-episode cancellation -> Ep3 still auto-advances because global _auto_next stayed True!
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[2]) is True
        player._on_dur(600_000)
        assert player._cancelled_auto_next_ep is None

        # Test backward seek during countdown cancels Ep3 auto-advance ONLY (preserving _auto_next == True)
        mp.pos = 596_000
        player._on_pos(596_000)
        assert player.is_next_countdown_active() is True
        player._jump_to_ms(520_000)
        assert player.is_next_countdown_active() is False
        assert player._cancelled_auto_next_ep is not None
        assert player._auto_next is True
        player._on_media_status(QMediaPlayer.MediaStatus.EndOfMedia)
        assert player._cur_episode.name == "第03集"

        # Test clicking [取消连播 (Esc)] on Ep1 cancels ONLY Ep1 without mutating _auto_next
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(600_000)
        mp.pos = 596_000
        player._on_pos(596_000)
        assert player.is_next_countdown_active() is True
        player._next_banner_cancel_btn.click()
        assert player.is_next_countdown_active() is False
        assert player._next_banner.isHidden() is True
        assert player._cancelled_auto_next_ep is not None
        assert player._auto_next is True

        # Test clicking [立即播放 (N)] advances immediately
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[1]) is True
        player._on_dur(600_000)
        mp.pos = 596_000
        player._on_pos(596_000)
        assert player.is_next_countdown_active() is True
        player._next_banner_go_btn.click()
        assert player._cur_episode.name == "第03集"
        assert player.is_next_countdown_active() is False
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. S Key Native-Frame Screenshot + FrameTransform + Clipboard + Privacy Mode
# ==============================================================================
def test_s_key_native_frame_screenshot_transform_clipboard_and_privacy_mode(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _wire_fake_player(player, monkeypatch)
    item = _make_item()

    # Build asymmetric 12x6 test image with 4 distinct corner pixels
    src_img = QImage(12, 6, QImage.Format_ARGB32)
    src_img.fill(QColor(20, 20, 20))
    c_tl = QColor(220, 30, 30)
    c_tr = QColor(30, 220, 30)
    c_bl = QColor(30, 30, 220)
    c_br = QColor(240, 240, 240)
    src_img.setPixelColor(0, 0, c_tl)
    src_img.setPixelColor(11, 0, c_tr)
    src_img.setPixelColor(0, 5, c_bl)
    src_img.setPixelColor(11, 5, c_br)

    class _FakeFrame:
        def isValid(self) -> bool:  # noqa: N802
            return True

        def toImage(self) -> QImage:  # noqa: N802
            return QImage(src_img)

    class _FakeSink:
        def videoFrame(self):  # noqa: N802
            return _FakeFrame()

    mp._sink = _FakeSink()

    try:
        player.resize(960, 600)
        player.show()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        vw = _FakeVideoChild(player._stage_stack)
        player._stage_stack.addWidget(vw)
        player._video_widget = vw

        # Rotate 90 deg clockwise + mirror horizontally -> 12x6 becomes 6x12!
        # After 90 deg CW: TL->(5,0), BL->(0,0); after H-mirror: (5,0)->(0,0) so TL ends at (0,0) and BL ends at (5,0)!
        player._frame_transform._rotation = 90
        player._frame_transform._mirrored = True
        player.setFocus()
        qapp.processEvents()

        # Press S key: copies transformed native frame to clipboard AND saves atomically
        QTest.keyClick(player, Qt.Key_S)
        qapp.processEvents()

        cb_img = QGuiApplication.clipboard().image()
        assert not cb_img.isNull()
        assert cb_img.width() == 6 and cb_img.height() == 12
        assert cb_img.pixelColor(0, 0) == c_tl
        assert cb_img.pixelColor(5, 0) == c_bl
        assert cb_img.pixelColor(0, 11) == c_tr
        assert cb_img.pixelColor(5, 11) == c_br

        shot_dir = tmp_path / "out" / "CinemaScreenshots"
        saved_files = list(shot_dir.glob("*.png"))
        assert len(saved_files) == 1
        disk_img = QImage(str(saved_files[0]))
        assert disk_img.width() == 6 and disk_img.height() == 12
        assert disk_img.pixelColor(0, 0) == c_tl

        # Privacy mode: clipboard-only, ZERO blocking dialog, ZERO new disk file!
        confirm_calls: list[str] = []
        player.screenshot_confirm = lambda p: (confirm_calls.append(p), True)[1]
        player.set_privacy_mode(True)
        QGuiApplication.clipboard().clear()

        res = player.capture_screenshot()
        assert res == "clipboard"
        assert confirm_calls == []
        assert len(list(shot_dir.glob("*.png"))) == 1  # No new file written!
        cb_priv = QGuiApplication.clipboard().image()
        assert not cb_priv.isNull()
        assert cb_priv.width() == 6 and cb_priv.height() == 12
        assert "剪贴板" in player._last_osd_text

        # Also verify dbPlayerWindow ancestor triggers privacy mode automatically without blocking dialog!
        wrapper = QWidget()
        wrapper.setObjectName("dbPlayerWindow")
        priv_player = CinemaPlayerWidget(host, wrapper)
        priv_mp = _wire_fake_player(priv_player, monkeypatch)
        priv_mp._sink = _FakeSink()
        priv_player._cur_item = item
        priv_player._video_widget = _FakeVideoChild(priv_player._stage_stack)
        priv_confirm: list[str] = []
        priv_player.screenshot_confirm = lambda p: (priv_confirm.append(p), True)[1]
        try:
            assert priv_player.privacy_mode is True
            assert priv_player.capture_screenshot() == "clipboard"
            assert priv_confirm == []
            assert len(list(shot_dir.glob("*.png"))) == 1
        finally:
            priv_player.shutdown()
            wrapper.deleteLater()
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. Zero-Reparenting _VideoViewportContainer & 5-Mode A-Key Aspect Cycle
# ==============================================================================
def test_zero_reparent_video_viewport_5_mode_aspect_cycle_a_key(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player import (
        CinemaPlayerWidget,
        _VideoViewportContainer,
        _compute_viewport_child_rect,
    )

    # Pure math checks on ultrawide (2560x1080) and narrow (940x620) containers
    assert _compute_viewport_child_rect(2560, 1080, "fit") == QRect(0, 0, 2560, 1080)
    assert _compute_viewport_child_rect(2560, 1080, "16:9") == QRect(320, 0, 1920, 1080)
    assert _compute_viewport_child_rect(2560, 1080, "4:3") == QRect(560, 0, 1440, 1080)
    r_21_uw = _compute_viewport_child_rect(2560, 1080, "21:9")
    assert r_21_uw.height() == 1080 and abs((r_21_uw.width() / r_21_uw.height()) - (21.0 / 9.0)) < 0.01

    r_16_n = _compute_viewport_child_rect(940, 620, "16:9")
    assert r_16_n.width() == 940 and abs((r_16_n.width() / r_16_n.height()) - (16.0 / 9.0)) < 0.01
    r_43_n = _compute_viewport_child_rect(940, 620, "4:3")
    assert r_43_n.height() == 620 and abs((r_43_n.width() / r_43_n.height()) - (4.0 / 3.0)) < 0.01
    r_21_n = _compute_viewport_child_rect(940, 620, "21:9")
    assert r_21_n.width() == 940 and abs((r_21_n.width() / r_21_n.height()) - (21.0 / 9.0)) < 0.02

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    _wire_fake_player(player, monkeypatch)

    try:
        vp, vw = player._create_video_viewport_and_widget(_FakeVideoChild)
        player._stage_stack.addWidget(vp)
        player._video_viewport = vp
        player._video_widget = vw
        player._show_video_stage()
        assert isinstance(vp, _VideoViewportContainer)
        assert vp.autoFillBackground() is True
        assert vp.palette().color(QPalette.ColorRole.Window) == QColor(Qt.GlobalColor.black)
        assert vw.parent() is vp
        vw.parent_changes = 0

        player.resize(1260, 830)
        player.show()
        player.setFocus()
        qapp.processEvents()

        # Cycle A key across all 5 modes and back to fit!
        expected_cycle = [
            ("fill", "铺满裁切", Qt.KeepAspectRatioByExpanding),
            ("16:9", "16:9", Qt.IgnoreAspectRatio),
            ("4:3", "4:3", Qt.IgnoreAspectRatio),
            ("21:9", "21:9", Qt.IgnoreAspectRatio),
            ("fit", "适应", Qt.KeepAspectRatio),
        ]
        assert player.aspect_mode == "fit"
        for mode, label, qt_ar in expected_cycle:
            QTest.keyClick(player, Qt.Key_A)
            qapp.processEvents()
            assert player.aspect_mode == mode
            assert label in player._last_osd_text
            assert vw.aspect_ratio_mode == qt_ar
            assert vw.parent() is vp

        # Verify 16:9 inside an ultrawide viewport is pillarboxed (NOT free-stretched to full viewport!)
        vp.resize(1280, 540)
        player.set_aspect_mode("16:9", announce=False)
        qapp.processEvents()
        assert vw.geometry() == QRect(160, 0, 960, 540)
        assert vw.width() < vp.width()

        # Fullscreen transitions NEVER reparent QVideoWidget!
        player.set_fullscreen_state(True)
        qapp.processEvents()
        player.set_fullscreen_state(False)
        qapp.processEvents()
        assert vw.parent() is vp
        assert vw.parent_changes == 0
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 5. Fine Subtitle Sync ([/], Shift+[/], \) & 350ms Debounced Ctrl+[/]/\ Audio Sync
# ==============================================================================
def test_fine_subtitle_sync_and_debounced_ctrl_itsoffset_audio_sync(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player import AUDIO_SYNC_DEBOUNCE_MS, CinemaPlayerWidget

    assert AUDIO_SYNC_DEBOUNCE_MS == 350

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _wire_fake_player(player, monkeypatch)
    item = _make_item()

    remux_calls: list[dict[str, object]] = []
    reg_calls: list[str] = []
    orig_reg = player._proxy.register_stream

    def _spy_reg(url: str, **kw) -> str:
        reg_calls.append(url)
        return orig_reg(url, **kw)

    def _spy_remux(url: str, **kw) -> str:
        remux_calls.append({"url": url, **kw})
        return f"http://127.0.0.1:49980/remux/sync_{len(remux_calls)}.ts"

    monkeypatch.setattr(player._proxy, "register_stream", _spy_reg)
    monkeypatch.setattr(player._proxy, "register_remux_stream", _spy_remux)

    try:
        player.resize(1040, 640)
        player.show()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(1_800_000)
        mp.pos = 125_000
        player._on_pos(125_000)
        player.set_subtitle_track(
            SubtitleTrack([SubtitleCue(124_900, 126_000, "精确字幕校准")], source_name="sync.srt"),
            "sync.srt",
        )
        player.setFocus()
        qapp.processEvents()

        # 1. Fine subtitle sync: [ / ] = ±100ms, Shift+[/] = ±500ms, \ = reset 0ms
        assert player.subtitle_offset_ms == 0
        QTest.keyClick(player, Qt.Key_BracketLeft)
        assert player.subtitle_offset_ms == -100
        QTest.keyClick(player, Qt.Key_BracketRight)
        assert player.subtitle_offset_ms == 0
        QTest.keyClick(player, Qt.Key_BracketRight)
        assert player.subtitle_offset_ms == 100

        # Shift+[ via Key_BracketLeft+ShiftModifier and Shift+] via Key_BraceRight+ShiftModifier
        QApplication.sendEvent(
            player, QKeyEvent(QEvent.KeyPress, Qt.Key_BracketLeft, Qt.ShiftModifier, "{", False)
        )
        assert player.subtitle_offset_ms == -400
        QApplication.sendEvent(
            player, QKeyEvent(QEvent.KeyPress, Qt.Key_BraceRight, Qt.ShiftModifier, "}", False)
        )
        assert player.subtitle_offset_ms == 100

        QTest.keyClick(player, Qt.Key_Backslash)
        assert player.subtitle_offset_ms == 0
        assert "0.0s" in player._last_osd_text

        # 2. Debounced Ctrl+[/] (±100ms, 350ms batch) -> single -itsoffset remux preserving position 125s!
        assert player._audio_sync_timer.interval() == 350
        remux_calls.clear()
        for _ in range(3):
            QTest.keyClick(player, Qt.Key_BracketRight, Qt.ControlModifier)
        assert player.audio_offset_ms == 300
        assert player._audio_sync_timer.isActive() is True
        assert remux_calls == []  # Debounced! Not yet dispatched!

        _wait_until(qapp, lambda: len(remux_calls) == 1, timeout_s=1.5)
        assert remux_calls[0]["audio_offset_ms"] == 300
        assert remux_calls[0]["start_sec"] == pytest.approx(125.0, abs=0.2)
        assert player._audio_sync_remux_active is True
        assert player.last_valid_position_ms() == 125_000

        # Negative adjustment via Ctrl+[
        QTest.keyClick(player, Qt.Key_BracketLeft, Qt.ControlModifier)
        QTest.keyClick(player, Qt.Key_BracketLeft, Qt.ControlModifier)
        QTest.keyClick(player, Qt.Key_BracketLeft, Qt.ControlModifier)
        QTest.keyClick(player, Qt.Key_BracketLeft, Qt.ControlModifier)
        assert player.audio_offset_ms == -100
        _wait_until(qapp, lambda: len(remux_calls) == 2, timeout_s=1.5)
        assert remux_calls[1]["audio_offset_ms"] == -100

        # Ctrl+\ resets audio offset to 0ms and restores normal non-remux proxy stream at preserved position!
        reg_calls.clear()
        QTest.keyClick(player, Qt.Key_Backslash, Qt.ControlModifier)
        assert player.audio_offset_ms == 0
        _wait_until(qapp, lambda: player._audio_sync_remux_active is False, timeout_s=1.5)
        assert len(reg_calls) == 1
        assert player._pending_seek_ms == 125_000

        # Failure resilience: remux error logs E_AUDIO_SYNC_REMUX cleanly without crashing
        monkeypatch.setattr(
            player._proxy,
            "register_remux_stream",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("ffmpeg unavailable")),
        )
        player.adjust_audio_offset(100)
        assert player._apply_pending_audio_offset_remux() is False
        assert player._last_diag_code == "E_AUDIO_SYNC_REMUX"
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 6. Fullscreen Edge Zero-Defect (Lifted Subtitle Inset, Floating Banner, Spacing=0)
#    + Static Hygiene + WCAG >= 4.5:1 + Real Offscreen 1260x830 Screenshots
# ==============================================================================
def test_fullscreen_edge_zero_defect_lifted_subtitle_inset_hygiene_and_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    # 1. Static source hygiene on cinema_player.py
    cp_path = _REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player.py"
    cp_src = cp_path.read_text(encoding="utf-8")
    assert not _HEX_RE.search(cp_src), f"Hardcoded hex literal found: {_HEX_RE.findall(cp_src)}"
    tree = ast.parse(cp_src)
    bare_excepts = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.ExceptHandler)
        and len(n.body) == 1
        and isinstance(n.body[0], ast.Pass)
        and (n.type is None or (isinstance(n.type, ast.Name) and n.type.id == "Exception"))
    ]
    assert bare_excepts == [], f"Bare except Exception: pass at lines {bare_excepts}"
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setToolTip"
            and node.args
            and isinstance(node.args[-1], ast.Constant)
            and isinstance(node.args[-1].value, str)
        ):
            visible = re.sub(r"\s+", "", node.args[-1].value)
            assert len(visible) <= 20, f"cinema_player.py:{node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"

    # 2. Screenshot output destinations
    shot_dirs: list[Path] = []
    if env_dir := os.environ.get("E10_SHOTS"):
        shot_dirs.append(Path(env_dir))
    if brain_dir := os.environ.get("E10_BRAIN_SHOTS"):
        shot_dirs.append(Path(brain_dir))
    if not shot_dirs:
        shot_dirs.append(tmp_path / "screens")
    for d in shot_dirs:
        d.mkdir(parents=True, exist_ok=True)

    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "shot_state")
    player = win.player
    mp = _wire_fake_player(player, monkeypatch)

    try:
        item = _make_item(title="银河边界")
        win.resize(1260, 830)
        win.show()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        win.set_title("银河边界 · 第01集")
        player._on_dur(2_700_000)
        mp.pos = 2_695_000
        player.set_subtitle_track(
            SubtitleTrack(
                [SubtitleCue(0, 2_700_000, "星环轨道校准完成，全屏字幕自动上抬避让控制栏。")],
                source_name="银河边界.srt",
            ),
            "银河边界.srt",
        )
        player.seek_slider.set_buffer_progress(0.98)

        # Windowed baseline: subtitle bottom inset is 28px
        assert player._subtitle_bottom_inset_px == 28
        assert player._subtitle_overlay.bottom_inset_px == 28

        # Enter fullscreen cleanly at exact 1260x830 without offscreen showFullScreen clamp
        win._watch_hdr.setVisible(False)
        win._watch_lay.setContentsMargins(0, 0, 0, 0)
        win._watch_lay.setSpacing(0)
        player.set_fullscreen_state(True)
        win.resize(1260, 830)
        qapp.processEvents()

        # Zero edge gap & detached floating overlays
        assert player._root_lay.spacing() == 0
        assert player._root_lay.contentsMargins() == QMargins(0, 0, 0, 0)
        assert player._root_lay.indexOf(player._top_bar) == -1
        assert player._root_lay.indexOf(player._ctrl_bar) == -1
        assert player._root_lay.indexOf(player._next_banner) == -1

        # Trigger prewarm + 5s countdown banner in fullscreen!
        player._on_pos(2_695_000)
        _wait_until(qapp, lambda: bool(player.prewarmed_next_info()["proxy_url"]), timeout_s=2.0)
        player._on_prefetch_ready_ui(
            item.routes[0].episodes[1].url,
            str(player.prewarmed_next_info()["proxy_url"]),
        )
        qapp.processEvents()

        # Dual-row fullscreen _ctrl_bar visible -> subtitle overlay MUST lift cleanly above _ctrl_bar!
        ctrl_global_top = player.mapToGlobal(player._ctrl_bar.geometry().topLeft()).y()
        sub = player._subtitle_overlay
        assert player._subtitle_bottom_inset_px >= player._ctrl_bar.height() + 16
        assert sub.bottom_inset_px == player._subtitle_bottom_inset_px
        assert sub.geometry().bottom() < ctrl_global_top

        # Floating _next_banner sits inside fullscreen stage, above _ctrl_bar, and does NOT collide with subtitle!
        assert player._next_banner.isHidden() is False
        assert player._next_banner.geometry().bottom() < player._ctrl_bar.geometry().top()
        sub_local_rect = QRect(player.mapFromGlobal(sub.pos()), sub.size())
        assert not player._next_banner.geometry().intersects(sub_local_rect)

        # Auto-hiding fullscreen controls lowers subtitle inset smoothly back to 28px while countdown stays floating!
        monkeypatch.setattr(player, "_cursor_over_chrome", lambda: False)
        sub_y_lifted = sub.geometry().bottom()
        player._hide_fullscreen_chrome()
        qapp.processEvents()
        assert player._ctrl_bar.isHidden() is True
        assert player._subtitle_bottom_inset_px == 28
        assert sub.bottom_inset_px == 28
        assert sub.geometry().bottom() > sub_y_lifted
        assert player._next_banner.isHidden() is False

        # Re-revealing chrome lifts subtitle smoothly back above _ctrl_bar!
        player._reveal_fullscreen_chrome()
        qapp.processEvents()
        assert player._ctrl_bar.isHidden() is False
        assert player._subtitle_bottom_inset_px >= player._ctrl_bar.height() + 16
        assert sub.geometry().bottom() < ctrl_global_top

        # Capture real offscreen 1260x830 screenshots in obsidian & alabaster
        for th_name in STUDIO_THEMES:
            studio_theme.apply(th_name, app=qapp)
            qapp.setPalette(build_studio_palette(th_name, accent_key=studio_theme.accent_key))
            win.apply_theme()
            player.apply_theme()
            win.resize(1260, 830)
            player._position_fullscreen_overlays()
            player._update_subtitle_overlay(2_695_000)
            qapp.processEvents()

            # WCAG >= 4.5:1 checks including translucent fullscreen banner & subtitle overlay
            t = studio_theme.token
            assert _wcag_contrast(t("text"), t("bg")) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), t("bg")) >= 4.5, th_name
            assert _wcag_contrast(t("text"), t("card2")) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), t("card2")) >= 4.5, th_name
            sub_fg = t("text") if studio_theme.is_dark else t("surface")
            sub_bg = t("bg") if studio_theme.is_dark else t("text")
            assert _wcag_contrast(sub_fg, sub_bg) >= 4.5, th_name
            banner_bg = studio_theme.color("card2")
            banner_alpha = (232 if studio_theme.is_dark else 244) / 255.0
            blended_banner = QColor(
                int(round(banner_bg.red() * banner_alpha)),
                int(round(banner_bg.green() * banner_alpha)),
                int(round(banner_bg.blue() * banner_alpha)),
            )
            assert _wcag_contrast(t("text"), blended_banner) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), blended_banner) >= 4.5, th_name

            # Paint crisp themed stage backdrop
            fs_sz = player._stage_stack.size()
            fs_canvas = QImage(max(320, fs_sz.width()), max(180, fs_sz.height()), QImage.Format_ARGB32)
            fp = QPainter(fs_canvas)
            fp.setRenderHint(QPainter.Antialiasing, True)
            fgrad = QLinearGradient(0, 0, fs_canvas.width(), fs_canvas.height())
            fgrad.setColorAt(0.0, QColor(t("bg")))
            fgrad.setColorAt(0.5, QColor(t("card2")))
            fgrad.setColorAt(1.0, QColor(t("surface")))
            fp.fillRect(fs_canvas.rect(), fgrad)
            fp.setPen(QColor(t("text")))
            fp.setFont(mono_font(20.0, bold=True))
            fp.drawText(
                fs_canvas.rect().adjusted(0, -48, 0, -48),
                Qt.AlignCenter,
                "银河边界 · 第01集  [全屏 5s 倒计时 + 字幕上抬避让]",
            )
            fp.setPen(QColor(t("muted")))
            fp.setFont(mono_font(11.5, bold=False))
            fp.drawText(
                fs_canvas.rect().adjusted(0, 4, 0, 4),
                Qt.AlignCenter,
                "85% 预热(600s TTL) · A 五档比例 · S 剪贴板截图 · [/] ±0.1s 字幕 · Ctrl+[/] 音画同步",
            )
            fp.end()
            player._placeholder.setPixmap(QPixmap.fromImage(fs_canvas))
            player._stage_stack.setCurrentWidget(player._placeholder)
            player._position_fullscreen_overlays()
            player._update_subtitle_overlay(2_695_000)
            qapp.processEvents()

            # Grab main window and composite real rendered _SubtitleOverlay at its exact lifted stage position
            pix = win.grab()
            assert pix.width() == 1260 and pix.height() == 830
            sub_pix = sub.grab()
            sub_local = win.mapFromGlobal(sub.pos())
            comp = QPainter(pix)
            comp.drawPixmap(sub_local, sub_pix)
            comp.end()

            for d in shot_dirs:
                out_fp = d / f"E10_fullscreen_countdown_{th_name}.png"
                assert pix.save(str(out_fp), "PNG")
                assert out_fp.is_file() and out_fp.stat().st_size > 12_288

        # Exit fullscreen restores layout + 28px inset, and hiding stops ALL QTimers (0% idle CPU)
        player.set_fullscreen_state(False)
        win._watch_hdr.setVisible(True)
        win._watch_lay.setContentsMargins(10, 8, 10, 8)
        win._watch_lay.setSpacing(10)
        qapp.processEvents()
        assert player._root_lay.indexOf(player._next_banner) >= 0
        assert player._subtitle_bottom_inset_px == 28

        player._audio_sync_timer.start(350)
        win.hide()
        qapp.processEvents()
        assert [tmr for tmr in player.findChildren(QTimer) if tmr.isActive()] == []
    finally:
        win.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)

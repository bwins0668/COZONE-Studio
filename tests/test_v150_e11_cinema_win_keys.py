"""COZONE Studio v1.5.0 E11: CinemaPlayerWindow full pro-key forwarding
(S/A/I/N/P/[/]/\\ + Shift coarse subtitle sync + Ctrl -itsoffset audio sync),
Esc 5s next-episode countdown cancellation priority, v1.4.0 invariants & 1260x830 screenshots.

Strictly 100% offline: all files & SQLite state live under ``tmp_path``.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QKeyEvent, QLinearGradient, QMoveEvent, QPainter, QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QMenu, QPushButton

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_store import CinemaStore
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


def _wcag_contrast(fg_hex: str, bg_hex: str) -> float:
    def _lin(ch: int) -> float:
        c = ch / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    def _rel_lum(col: QColor) -> float:
        return 0.2126 * _lin(col.red()) + 0.7152 * _lin(col.green()) + 0.0722 * _lin(col.blue())

    l1 = _rel_lum(QColor(fg_hex))
    l2 = _rel_lum(QColor(bg_hex))
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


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
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


class _FakeMediaPlayer(QObject):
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
        self.pos = 180_000
        self.dur = 2_700_000
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.PlayingState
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
        u = qurl.toString()
        if u:
            self.sources.append(u)

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _sample_item(*, key: str = "e11-item|2026", title: str = "星海航道") -> CinemaItem:
    eps = tuple(
        PlayEpisode(f"第{i:02d}集", f"https://cdn.example.invalid/e11/ep{i}.m3u8", i - 1)
        for i in range(1, 6)
    )
    routes = (
        PlayRoute("主线", "src_main", "主源", eps, quality="1080P", latency_ms=88),
        PlayRoute("备线", "src_bak", "备源", eps, quality="1080P", latency_ms=126),
    )
    return CinemaItem(
        key=key,
        title=title,
        source_id="src_main",
        source_name="主源",
        vod_id="15011",
        year="2026",
        category="科幻",
        remarks="5集全 · 1080P",
        routes=routes,
    )


def _install_fake_player(player, monkeypatch: pytest.MonkeyPatch) -> _FakeMediaPlayer:
    mp = _FakeMediaPlayer(player)
    player._mp = mp
    seq = [0]

    def _fake_reg(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49992/stream/e11_{seq[0]}/index.m3u8?src={url}"

    monkeypatch.setattr(player._proxy, "register_stream", _fake_reg)
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)
    return mp


# ==============================================================================
# 1. Key Tables & ShortcutOverride Rules
# ==============================================================================
def test_forwarded_player_keys_contract_includes_all_v150_pro_keys() -> None:
    from cozone.gui.studio import cinema_player_window as cpw_mod
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    expected_keys = {
        Qt.Key_M,
        Qt.Key_B,
        Qt.Key_X,
        Qt.Key_C,
        Qt.Key_Z,
        Qt.Key_S,
        Qt.Key_A,
        Qt.Key_I,
        Qt.Key_N,
        Qt.Key_P,
        Qt.Key_Comma,
        Qt.Key_Period,
        Qt.Key_BracketLeft,
        Qt.Key_BracketRight,
        Qt.Key_Backslash,
    }
    assert expected_keys.issubset(cpw_mod._FORWARDED_PLAYER_KEYS)
    assert CinemaPlayerWindow._FORWARDED_PLAYER_KEYS == cpw_mod._FORWARDED_PLAYER_KEYS
    assert {Qt.Key_BracketLeft, Qt.Key_BracketRight, Qt.Key_BraceLeft, Qt.Key_BraceRight}.issubset(
        CinemaPlayerWindow._SHIFT_SYNC_KEYS
    )
    assert {Qt.Key_BracketLeft, Qt.Key_BracketRight, Qt.Key_Backslash}.issubset(
        CinemaPlayerWindow._CTRL_SYNC_KEYS
    )

    # ShortcutOverride covers unmodified pro keys + Shift+[/] + Ctrl+[/]/\ ONLY (not Alt+P / Ctrl+C / Shift+S)
    for k in expected_keys:
        assert CinemaPlayerWindow._is_window_shortcut_override(k, Qt.NoModifier) is True
    for k in (Qt.Key_BracketLeft, Qt.Key_BracketRight, Qt.Key_BraceLeft, Qt.Key_BraceRight):
        assert CinemaPlayerWindow._is_window_shortcut_override(k, Qt.ShiftModifier) is True
    for k in (Qt.Key_BracketLeft, Qt.Key_BracketRight, Qt.Key_Backslash):
        assert CinemaPlayerWindow._is_window_shortcut_override(k, Qt.ControlModifier) is True

    # Non-forwarded modifier combos must NOT be hijacked
    assert CinemaPlayerWindow._is_window_shortcut_override(Qt.Key_P, Qt.AltModifier) is False
    assert CinemaPlayerWindow._is_window_shortcut_override(Qt.Key_S, Qt.ControlModifier) is False
    assert CinemaPlayerWindow._is_window_shortcut_override(Qt.Key_A, Qt.ControlModifier) is False
    assert CinemaPlayerWindow._is_window_shortcut_override(Qt.Key_C, Qt.ControlModifier) is False
    assert CinemaPlayerWindow._is_window_shortcut_override(Qt.Key_S, Qt.ShiftModifier) is False
    assert CinemaPlayerWindow._is_window_shortcut_override(
        Qt.Key_BracketLeft, Qt.ControlModifier | Qt.ShiftModifier
    ) is False


# ==============================================================================
# 2. Pro-Key Forwarding S/A/I/N/P/[/]/\ From Header, Drawer & Player (No Double-Fire)
# ==============================================================================
def test_pro_key_forwarding_s_a_i_n_p_backslash_across_focus_targets_and_live_mode(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    mp = _install_fake_player(player, monkeypatch)

    ep_btn = QPushButton("第02集", win._watch_side)
    win._watch_side.body_layout().addWidget(ep_btn)

    shots: list[int] = []
    aspects: list[int] = []
    huds: list[int] = []
    next_eps: list[int] = []
    prev_eps: list[int] = []
    next_chs: list[int] = []
    prev_chs: list[int] = []

    monkeypatch.setattr(player, "capture_screenshot", lambda: (shots.append(1), "")[1])
    orig_cycle_aspect = player._cycle_aspect
    monkeypatch.setattr(player, "_cycle_aspect", lambda: (aspects.append(1), orig_cycle_aspect())[1])
    orig_toggle_hud = player._toggle_tech_hud
    monkeypatch.setattr(player, "_toggle_tech_hud", lambda: (huds.append(1), orig_toggle_hud())[1])
    player.next_episode_requested.connect(lambda: next_eps.append(1))
    player.prev_episode_requested.connect(lambda: prev_eps.append(1))
    player.next_channel_requested.connect(lambda: next_chs.append(1))
    player.previous_channel_requested.connect(lambda: prev_chs.append(1))

    try:
        win.resize(1260, 830)
        win.show()
        item = _sample_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(2_700_000)
        mp.pos = 180_000
        player._on_pos(180_000)
        win.set_drawer_open(True)
        qapp.processEvents()

        # Verify ALL pro keys fire EXACTLY ONCE from header button, drawer button, AND embedded player child!
        for idx, target in enumerate((win.drawer_toggle_btn, ep_btn, player.play_btn), start=1):
            target.setFocus()
            qapp.processEvents()

            QTest.keyClick(target, Qt.Key_S)
            QTest.keyClick(target, Qt.Key_A)
            QTest.keyClick(target, Qt.Key_I)
            QTest.keyClick(target, Qt.Key_N)
            QTest.keyClick(target, Qt.Key_P)
            qapp.processEvents()

            assert len(shots) == idx
            assert len(aspects) == idx
            assert len(huds) == idx
            assert len(next_eps) == idx
            assert len(prev_eps) == idx

            # Subtitle offset shift + coarse Shift+[/] + Backslash reset to 0ms (exact single trigger)
            player._sub_offset_ms = 0
            QTest.keyClick(target, Qt.Key_BracketLeft, Qt.ShiftModifier)
            qapp.processEvents()
            assert player._sub_offset_ms == -500

            QTest.keyClick(target, Qt.Key_BracketRight, Qt.ShiftModifier)
            QTest.keyClick(target, Qt.Key_BracketRight, Qt.ShiftModifier)
            qapp.processEvents()
            assert player._sub_offset_ms == 500

            QTest.keyClick(target, Qt.Key_Backslash)
            qapp.processEvents()
            assert player._sub_offset_ms == 0

        # Auto-repeat guard suppresses repeated one-shot S/A/I/N/P/\ presses
        before_rep = (len(shots), len(aspects), len(huds), len(next_eps), len(prev_eps))
        for k in (Qt.Key_S, Qt.Key_A, Qt.Key_I, Qt.Key_N, Qt.Key_P, Qt.Key_Backslash):
            ev = QKeyEvent(QEvent.KeyPress, k, Qt.NoModifier, "", True, 1)
            assert win._handle_window_key_press(ev, target_obj=ep_btn) is True
        assert (len(shots), len(aspects), len(huds), len(next_eps), len(prev_eps)) == before_rep

        # Live mode: S/A/I/N/P still forward cleanly (N/P emit channel signals!), while VOD-only \ is ignored
        player.set_live_mode(True)
        qapp.processEvents()
        before_live = (len(shots), len(aspects), len(huds))
        QTest.keyClick(win.drawer_toggle_btn, Qt.Key_S)
        QTest.keyClick(win.drawer_toggle_btn, Qt.Key_A)
        QTest.keyClick(win.drawer_toggle_btn, Qt.Key_I)
        QTest.keyClick(win.drawer_toggle_btn, Qt.Key_N)
        QTest.keyClick(win.drawer_toggle_btn, Qt.Key_P)
        qapp.processEvents()
        assert len(shots) == before_live[0] + 1
        assert len(aspects) == before_live[1] + 1
        assert len(huds) == before_live[2] + 1
        assert len(next_chs) == 1
        assert len(prev_chs) == 1

        ev_bs = QKeyEvent(QEvent.KeyPress, Qt.Key_Backslash, Qt.NoModifier)
        assert win._handle_window_key_press(ev_bs, target_obj=win.drawer_toggle_btn) is False
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. Shift & Ctrl Modifier Preservation (Coarse Subtitle & Audio -itsoffset Sync)
#    + Delegation Priority + Text-Entry Safety
# ==============================================================================
def test_modifier_preservation_for_shift_subtitle_ctrl_audio_sync_and_text_entry_safety(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    _install_fake_player(player, monkeypatch)

    ep_btn = QPushButton("第03集", win._watch_side)
    win._watch_side.body_layout().addWidget(ep_btn)
    filter_edit = QLineEdit(win._watch_side)
    win._watch_side.body_layout().addWidget(filter_edit)

    try:
        win.resize(1260, 830)
        win.show()
        item = _sample_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        win.set_drawer_open(True)
        ep_btn.setFocus()
        qapp.processEvents()

        # Part A: Direct delegation to CinemaPlayerWidget._handle_player_key_press preserves exact modifiers!
        forwarded: list[tuple[int, Qt.KeyboardModifiers]] = []

        def _spy_handle(ev, *, target_obj=None) -> bool:
            forwarded.append((int(ev.key()), ev.modifiers()))
            ev.accept()
            return True

        orig_handle = player._handle_player_key_press
        monkeypatch.setattr(player, "_handle_player_key_press", _spy_handle)

        combos = (
            (Qt.Key_S, Qt.NoModifier),
            (Qt.Key_A, Qt.NoModifier),
            (Qt.Key_I, Qt.NoModifier),
            (Qt.Key_N, Qt.NoModifier),
            (Qt.Key_P, Qt.NoModifier),
            (Qt.Key_BracketLeft, Qt.NoModifier),
            (Qt.Key_BracketRight, Qt.NoModifier),
            (Qt.Key_Backslash, Qt.NoModifier),
            (Qt.Key_BracketLeft, Qt.ShiftModifier),
            (Qt.Key_BracketRight, Qt.ShiftModifier),
            (Qt.Key_BraceLeft, Qt.ShiftModifier),
            (Qt.Key_BraceRight, Qt.ShiftModifier),
            (Qt.Key_BracketLeft, Qt.ControlModifier),
            (Qt.Key_BracketRight, Qt.ControlModifier),
            (Qt.Key_Backslash, Qt.ControlModifier),
        )
        for k, m in combos:
            QTest.keyClick(ep_btn, k, m)
        qapp.processEvents()
        assert forwarded == [(int(k), m) for k, m in combos]

        # Real-keyboard Shift+{ / Shift+} normalizes to Shift+[/] if player only matches Key_BracketLeft/Right
        norm_received: list[tuple[int, Qt.KeyboardModifiers]] = []

        def _bracket_only_handle(ev, *, target_obj=None) -> bool:
            if ev.key() in (Qt.Key_BracketLeft, Qt.Key_BracketRight) and ev.modifiers() == Qt.ShiftModifier:
                norm_received.append((int(ev.key()), ev.modifiers()))
                ev.accept()
                return True
            return False

        monkeypatch.setattr(player, "_handle_player_key_press", _bracket_only_handle)
        QTest.keyClick(ep_btn, Qt.Key_BraceLeft, Qt.ShiftModifier)
        QTest.keyClick(ep_btn, Qt.Key_BraceRight, Qt.ShiftModifier)
        qapp.processEvents()
        assert norm_received == [
            (int(Qt.Key_BracketLeft), Qt.ShiftModifier),
            (int(Qt.Key_BracketRight), Qt.ShiftModifier),
        ]

        # Part B: Fallback path drives E10 audio sync methods (Ctrl+[/]/\) & subtitle reset (\) cleanly
        monkeypatch.setattr(player, "_handle_player_key_press", orig_handle)
        audio_deltas: list[int] = []
        audio_resets: list[int] = []
        sub_resets: list[int] = []
        monkeypatch.setattr(player, "adjust_audio_offset", lambda d: audio_deltas.append(int(d)), raising=False)
        monkeypatch.setattr(player, "reset_audio_offset", lambda: audio_resets.append(1), raising=False)
        monkeypatch.setattr(player, "reset_subtitle_offset", lambda: sub_resets.append(1), raising=False)

        QTest.keyClick(ep_btn, Qt.Key_BracketLeft, Qt.ControlModifier)
        QTest.keyClick(ep_btn, Qt.Key_BracketRight, Qt.ControlModifier)
        QTest.keyClick(ep_btn, Qt.Key_Backslash, Qt.ControlModifier)
        QTest.keyClick(ep_btn, Qt.Key_Backslash, Qt.NoModifier)
        qapp.processEvents()
        assert audio_deltas == [-100, 100]
        assert len(audio_resets) == 1
        assert len(sub_resets) == 1

        # Real-keyboard Shift+{ / Shift+} fallback adjusts subtitle offset by -/+500ms
        player._sub_offset_ms = 0
        QTest.keyClick(ep_btn, Qt.Key_BraceLeft, Qt.ShiftModifier)
        qapp.processEvents()
        assert player._sub_offset_ms == -500
        QTest.keyClick(ep_btn, Qt.Key_BraceRight, Qt.ShiftModifier)
        qapp.processEvents()
        assert player._sub_offset_ms == 0

        # Part C: Text-entry safety (QLineEdit & QSpinBox must NEVER be hijacked!)
        forwarded.clear()
        monkeypatch.setattr(player, "_handle_player_key_press", _spy_handle)
        filter_edit.setFocus()
        qapp.processEvents()
        for k in (Qt.Key_S, Qt.Key_A, Qt.Key_I, Qt.Key_N, Qt.Key_P, Qt.Key_BracketLeft, Qt.Key_BracketRight, Qt.Key_Backslash):
            QTest.keyClick(filter_edit, k)
        QTest.keyClick(filter_edit, Qt.Key_BracketLeft, Qt.ShiftModifier)
        QTest.keyClick(filter_edit, Qt.Key_BracketRight, Qt.ControlModifier)
        QTest.keyClick(filter_edit, Qt.Key_Backslash, Qt.ControlModifier)
        qapp.processEvents()
        assert forwarded == []
        assert "sainp[]\\" in filter_edit.text().lower()

        win.skip_intro_spin.setFocus()
        qapp.processEvents()
        QTest.keyClick(win.skip_intro_spin, Qt.Key_S)
        QTest.keyClick(win.skip_intro_spin, Qt.Key_BracketLeft, Qt.ControlModifier)
        qapp.processEvents()
        assert forwarded == []
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. Esc Priority: Cancel 5s Next-Episode Countdown FIRST -> Fullscreen -> Drawer
# ==============================================================================
def test_esc_cancels_5s_next_episode_countdown_first_before_fullscreen_and_drawer(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    _install_fake_player(player, monkeypatch)

    ep_btn = QPushButton("第02集", win._watch_side)
    win._watch_side.body_layout().addWidget(ep_btn)

    # Wire E10's exact 5s next-episode countdown contract onto the embedded player
    cd_timer = QTimer(player)
    cd_timer.setInterval(1000)
    cancel_calls: list[tuple[bool, bool]] = []
    player._next_countdown_timer = cd_timer
    player._cancelled_auto_next_ep = ""

    def _is_cd_active() -> bool:
        return bool(cd_timer.isActive())

    def _cancel_cd(suppress_episode: bool = True, announce: bool = True) -> bool:
        if not cd_timer.isActive():
            return False
        cd_timer.stop()
        player._next_banner.hide()
        if suppress_episode and player._cur_episode is not None:
            player._cancelled_auto_next_ep = player._cur_episode.url
        cancel_calls.append((bool(suppress_episode), bool(announce)))
        return True

    monkeypatch.setattr(player, "is_next_countdown_active", _is_cd_active, raising=False)
    monkeypatch.setattr(player, "cancel_next_episode_countdown", _cancel_cd, raising=False)

    try:
        win.resize(1260, 830)
        win.show()
        item = _sample_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._auto_next = True

        # Scenario A: Fullscreen + Drawer OPEN + 5s countdown ACTIVE ->
        #   Esc #1 cancels countdown ONLY (fullscreen & drawer stay intact; global _auto_next untouched!)
        #   Esc #2 exits fullscreen (drawer stays open)
        #   Esc #3 closes drawer
        win.set_drawer_open(True)
        player.toggle_fullscreen()
        qapp.processEvents()
        assert win._fullscreen is True
        assert player.is_fullscreen is True
        assert win.drawer_open is True

        cd_timer.start()
        player._next_banner_lbl.setText("5s 后连播「第02集」")
        player._next_banner.show()
        ep_btn.setFocus()
        qapp.processEvents()

        # Esc #1 -> cancels countdown FIRST!
        QTest.keyClick(ep_btn, Qt.Key_Escape)
        qapp.processEvents()
        assert cd_timer.isActive() is False
        assert player.is_next_countdown_active() is False
        assert player._next_banner.isHidden() is True
        assert cancel_calls == [(True, True)]
        assert player._cancelled_auto_next_ep == item.routes[0].episodes[0].url
        assert player._auto_next is True  # global auto-next setting NEVER mutated!
        assert win._fullscreen is True
        assert player.is_fullscreen is True
        assert win.drawer_open is True

        # Esc #2 -> exits fullscreen (drawer still open)
        QTest.keyClick(ep_btn, Qt.Key_Escape)
        qapp.processEvents()
        assert win._fullscreen is False
        assert player.is_fullscreen is False
        assert win.drawer_open is True

        # Esc #3 -> closes drawer
        QTest.keyClick(ep_btn, Qt.Key_Escape)
        qapp.processEvents()
        assert win.drawer_open is False

        # Scenario B: Windowed + Drawer OPEN + 5s countdown ACTIVE -> Esc cancels countdown BEFORE closing drawer!
        win.set_drawer_open(True)
        cd_timer.start()
        player._next_banner.show()
        qapp.processEvents()
        QTest.keyClick(win.drawer_toggle_btn, Qt.Key_Escape)
        qapp.processEvents()
        assert cd_timer.isActive() is False
        assert win.drawer_open is True
        QTest.keyClick(win.drawer_toggle_btn, Qt.Key_Escape)
        qapp.processEvents()
        assert win.drawer_open is False

        # Scenario C: Windowed + Drawer CLOSED + 5s countdown ACTIVE -> ShortcutOverride + Esc cancels countdown!
        cd_timer.start()
        player._next_banner.show()
        player.setFocus()
        qapp.processEvents()
        QTest.keyClick(player, Qt.Key_Escape)
        qapp.processEvents()
        assert cd_timer.isActive() is False
        assert player._next_banner.isHidden() is True

        # Scenario D: Minimal timer-only fallback (no is_next_countdown_active / cancel_next_episode_countdown)
        monkeypatch.delattr(player, "is_next_countdown_active", raising=False)
        monkeypatch.delattr(player, "cancel_next_episode_countdown", raising=False)
        fallback_calls: list[bool] = []

        def _legacy_cancel(*, by_user: bool = False) -> None:
            cd_timer.stop()
            player._next_banner.hide()
            fallback_calls.append(by_user)

        monkeypatch.setattr(player, "_cancel_next_countdown", _legacy_cancel, raising=False)
        win.set_drawer_open(True)
        cd_timer.start()
        player._next_banner.show()
        qapp.processEvents()
        QTest.keyClick(win.drawer_toggle_btn, Qt.Key_Escape)
        qapp.processEvents()
        assert cd_timer.isActive() is False
        assert fallback_calls == [True]
        assert win.drawer_open is True

        # Scenario E: Active QMenu popup is NOT intercepted by CinemaPlayerWindow.eventFilter
        menu = QMenu(win)
        try:
            cd_timer.start()
            monkeypatch.setattr(QApplication, "activePopupWidget", staticmethod(lambda: menu))
            ev_esc = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
            assert win.eventFilter(win.drawer_toggle_btn, ev_esc) is False
            assert cd_timer.isActive() is True
        finally:
            monkeypatch.setattr(QApplication, "activePopupWidget", staticmethod(lambda: None))
            cd_timer.stop()
            menu.deleteLater()
    finally:
        cd_timer.stop()
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 5. Preserved v1.4.0 Invariants, Fullscreen Subtitle Inset Sync, WCAG & Static Hygiene
# ==============================================================================
def test_preserved_invariants_single_header_move_sync_async_writer_wcag_and_hygiene(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    # Static hygiene checks on cinema_player_window.py
    win_fp = _REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player_window.py"
    src = win_fp.read_text(encoding="utf-8")
    assert not _HEX_RE.search(src), f"Hardcoded hex literal found: {_HEX_RE.findall(src)}"

    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                compact = re.sub(r"\s+", "", node.args[-1].value)
                assert len(compact) <= 20, f"line {node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"
        if isinstance(node, ast.ExceptHandler):
            is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
            if is_broad and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                pytest.fail(f"Bare except Exception: pass at line {node.lineno}")

    # Zero privacy_gate hits on E11 owned files
    from tools import privacy_gate

    needles = privacy_gate.words()
    if needles:
        for fp in (win_fp, _REPO_ROOT / "tests" / "test_v150_e11_cinema_win_keys.py"):
            raw = fp.name.encode("utf-8") + b"\n" + fp.read_bytes()
            assert not privacy_gate.hit(raw, needles), f"privacy_gate hit in {fp.relative_to(_REPO_ROOT)}"

    # Runtime invariants: single-header chrome, primary drawer hierarchy, moveEvent subtitle sync
    # (windowed + fullscreen lifted inset), async writer thread, and >= 4.5:1 WCAG contrast
    prev_theme = studio_theme.preference or studio_theme.name
    state_dir = tmp_path / "inv_state"
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=state_dir)
    player = win.player
    mp = _install_fake_player(player, monkeypatch)

    try:
        win.resize(1260, 830)
        win.show()
        item = _sample_item(key="e11-inv|2026", title="星海航道")
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._save_timer.stop()
        player._on_dur(2_700_000)
        qapp.processEvents()

        # Single-header chrome & primary 选集 / 线路 hierarchy
        assert win._watch_hdr.isVisible() is True
        assert player._top_bar.isVisible() is False
        assert win.drawer_toggle_btn.text() == "选集 / 线路"
        assert win.drawer_toggle_btn.property("tier") == "primary"

        # moveEvent subtitle sync (windowed inset = 28; fullscreen honors E10 _subtitle_bottom_inset_px)
        track = SubtitleTrack([SubtitleCue(0, 60_000, "E11 字幕跟随测试")], source_name="e11.srt")
        player.set_subtitle_track(track, "e11.srt")
        player._subtitle_overlay.setText("E11 字幕跟随测试")
        player._subtitle_overlay.adjustSize()
        anchor = player._stage_stack
        sub = player._subtitle_overlay

        old_pt = win.pos()
        win.move(QPoint(120, 80))
        QApplication.sendEvent(win, QMoveEvent(win.pos(), old_pt))
        qapp.processEvents()
        exp_win = anchor.mapToGlobal(QPoint(anchor.width() // 2, max(16, anchor.height() - 28)))
        assert sub.pos() == QPoint(exp_win.x() - sub.width() // 2, exp_win.y() - sub.height())

        player.set_fullscreen_state(True)
        win.set_fullscreen(True)
        qapp.processEvents()
        monkeypatch.setattr(player, "_subtitle_bottom_inset_px", 108, raising=False)
        win._sync_floating_overlays()
        qapp.processEvents()
        exp_fs = anchor.mapToGlobal(QPoint(anchor.width() // 2, max(16, anchor.height() - 108)))
        assert sub.pos() == QPoint(exp_fs.x() - sub.width() // 2, exp_fs.y() - sub.height())
        player.exit_fullscreen()
        win.set_fullscreen(False)
        qapp.processEvents()

        # Async progress writer runs off UI thread
        ui_tid = threading.get_ident()
        mp.pos = 345_000
        player._emit_progress()
        assert win._progress_writer.flush_sync(timeout=3.0) is True
        assert win._progress_writer.writes_completed >= 1
        assert ui_tid not in win._progress_writer.write_thread_ids
        verify_store = CinemaStore(state_dir)
        try:
            saved = verify_store.get_progress(item.key)
            assert saved is not None and saved.position_ms == 345_000
        finally:
            verify_store.close()

        # >= 4.5:1 WCAG contrast in obsidian & alabaster
        for th_name in ("obsidian", "alabaster"):
            studio_theme.apply(th_name, app=qapp)
            qapp.setPalette(build_studio_palette(th_name, accent_key=studio_theme.accent_key))
            win.apply_theme()
            qapp.processEvents()
            t = studio_theme.token
            assert _wcag_contrast(t("accent_fg"), t("accent")) >= 4.5, th_name
            assert _wcag_contrast(t("accent"), t("accent_bg")) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), t("bg")) >= 4.5, th_name
            assert _wcag_contrast(t("text"), t("hover")) >= 4.5, th_name
    finally:
        win.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)


# ==============================================================================
# 6. Real Offscreen 1260x830 Screenshots (obsidian & alabaster)
# ==============================================================================
def test_capture_e11_1260x830_screenshots_obsidian_and_alabaster(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    shot_dirs: list[Path] = []
    if env_dir := os.environ.get("E11_SHOTS"):
        shot_dirs.append(Path(env_dir))
    if brain_dir := os.environ.get("E11_BRAIN_SHOTS"):
        shot_dirs.append(Path(brain_dir))
    if not shot_dirs:
        shot_dirs.append(tmp_path / "screens")
    for d in shot_dirs:
        d.mkdir(parents=True, exist_ok=True)

    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "shot_state")
    player = win.player
    mp = _install_fake_player(player, monkeypatch)

    route_lbl = QLabel("线路：主线 · 1080P  ·  全快捷键直通", win._watch_side)
    route_lbl.setProperty("role", "muted")
    route_lbl.setTextFormat(Qt.PlainText)
    win._watch_side.body_layout().addWidget(route_lbl)
    for i in range(1, 6):
        b = QPushButton(f"第{i:02d}集" + (" · 播放中" if i == 1 else ""), win._watch_side)
        b.setProperty("tier", "primary" if i == 1 else "ghost")
        b.setFixedHeight(32)
        win._watch_side.body_layout().addWidget(b)
    hint_lbl = QLabel(
        "S 截图 · A 画面比例 · I 统计 · N/P 上下集\n"
        "[/] 字幕微调 · Shift+[/] ±0.5s · \\ 归零\n"
        "Ctrl+[/] 音画同步 · Ctrl+\\ 归零 · Esc 取消连播",
        win._watch_side,
    )
    hint_lbl.setProperty("role", "subtle")
    hint_lbl.setTextFormat(Qt.PlainText)
    win._watch_side.body_layout().addSpacing(8)
    win._watch_side.body_layout().addWidget(hint_lbl)
    win._watch_side.body_layout().addStretch(1)

    try:
        item = _sample_item(title="星海航道")
        win.resize(1260, 830)
        win.show()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        win.set_title("星海航道 · 第01集")
        win.set_drawer_open(True)
        player.set_series_skip_prefs(30, 90, announce=False)
        player._prewarm_next_emitted = True
        player._on_dur(2_700_000)
        mp.pos = 2_605_000
        player._on_pos(2_605_000)
        player.seek_slider.set_buffer_progress(0.98)
        player._next_banner_lbl.setText("5s 后自动连播「第02集」（已预热） · N 立即播 / Esc 取消")
        player._next_banner.show()

        for th_name in ("obsidian", "alabaster"):
            assert th_name in STUDIO_THEMES
            studio_theme.apply(th_name, app=qapp)
            qapp.setPalette(build_studio_palette(th_name, accent_key=studio_theme.accent_key))
            win.apply_theme()
            player.apply_theme()
            win.resize(1260, 830)
            qapp.processEvents()

            assert win._watch_hdr.isVisible() is True
            assert player._top_bar.isVisible() is False

            t = studio_theme.token
            st_sz = player._stage_stack.size()
            canvas = QImage(max(320, st_sz.width()), max(180, st_sz.height()), QImage.Format_ARGB32)
            p = QPainter(canvas)
            p.setRenderHint(QPainter.Antialiasing, True)
            grad = QLinearGradient(0, 0, canvas.width(), canvas.height())
            grad.setColorAt(0.0, QColor(t("bg")))
            grad.setColorAt(0.55, QColor(t("card2")))
            grad.setColorAt(1.0, QColor(t("surface")))
            p.fillRect(canvas.rect(), grad)
            p.setPen(QColor(t("text")))
            p.setFont(mono_font(16.0, bold=True))
            p.drawText(canvas.rect().adjusted(0, -32, 0, -32), Qt.AlignCenter, "星海航道 · 第01集  [1080P · 主线]")
            p.setPen(QColor(t("muted")))
            p.setFont(mono_font(10.5, bold=False))
            p.drawText(
                canvas.rect().adjusted(0, 10, 0, 10),
                Qt.AlignCenter,
                "43:25 / 45:00  ·  S/A/I/N/P  ·  Shift+[/] 字幕  ·  Ctrl+[/]/\\ 音画同步",
            )
            p.setPen(QColor(t("accent")))
            p.setFont(mono_font(10.0, bold=True))
            p.drawText(
                canvas.rect().adjusted(0, 44, 0, 44),
                Qt.AlignCenter,
                "Esc 优先取消 5s 连播倒计时，再退出全屏或收起侧栏",
            )
            p.end()
            player._placeholder.setPixmap(QPixmap.fromImage(canvas))
            player._stage_stack.setCurrentWidget(player._placeholder)
            qapp.processEvents()

            pix = win.grab()
            assert pix.width() == 1260 and pix.height() == 830
            for out_dir in shot_dirs:
                fp = out_dir / f"E11_cinema_window_{th_name}.png"
                assert pix.save(str(fp), "PNG")
                assert fp.is_file() and fp.stat().st_size > 16_384
    finally:
        win.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)

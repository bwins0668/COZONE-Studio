"""COZONE v1.0.0 portal standalone player hardware media keys & position-preserving candidate failover tests.

Strictly 100% offline: all filesystem/env state is isolated under ``tmp_path`` and zero network calls occur.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cozone.core import db_credentials, settings
    from cozone.gui.studio import media_focus as mf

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
        "cozone.gui.studio.javdb_player_host",
        "cozone.gui.studio.javdb_player_window",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    mf.reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        mf.reset_media_focus_for_tests()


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


def _item(n: int = 1, *, code: str | None = None, title: str = "测试影片"):
    from cozone.core.cinema_models import CinemaItem

    num = f"ABC-{n:03d}" if code is None else code
    full_title = f"{num} {title}".strip() if num else title
    return CinemaItem(
        key=f"portal:item-{n}",
        title=full_title,
        source_id="javdb",
        source_name="JavDB",
        vod_id=num or title,
        remarks=f"{num} · 120 分钟" if num else "",
    )


def _cand(idx: int, quality: str = "1080p"):
    from cozone.core.javdb_models import JavdbStreamCandidate

    return JavdbStreamCandidate(
        url=f"https://cdn.example.invalid/v100/{idx}/index.m3u8",
        label=f"线路 {idx}",
        kind="full",
        quality=quality,
    )


def _make_window(qapp: QApplication):
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow

    win = JavdbPlayerWindow(lambda: None)
    calls: list[SimpleNamespace] = []

    def _play_episode(item, route, ep, *, resume_ms=0, headers=None, **_kw):
        if win.player._mp is None:
            win.player._mp = _FakeMp(win)
        win.player._cur_item = item
        win.player._cur_route = route
        win.player._cur_episode = ep
        win.player._playback_generation += 1
        win.player._dur_ms = win.player._mp.dur
        win.player._mp.pos = int(resume_ms or 0)
        win.player._mp.play()
        calls.append(
            SimpleNamespace(
                item=item,
                route=route,
                url=ep.url,
                resume_ms=int(resume_ms or 0),
                headers=dict(headers or {}),
            )
        )
        win.player.playback_generation_changed.emit(win.player._playback_generation)
        return True

    win.player.play_episode = _play_episode
    win.calls = calls  # type: ignore[attr-defined]
    return win


def test_portal_media_focus_action_registration_and_guard_resilience(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import media_focus as mf

    captured_actions: dict[str, dict] = {}
    orig_reg = getattr(mf, "register_media_actions", None)

    def _spy_register(owner_key: str, actions) -> None:
        if actions is None:
            captured_actions.pop(owner_key, None)
        else:
            captured_actions[owner_key] = dict(actions)
        if callable(orig_reg):
            orig_reg(owner_key, actions)

    monkeypatch.setattr(mf, "register_media_actions", _spy_register, raising=False)

    win = _make_window(qapp)
    try:
        resolved: list[object] = []
        closed_events: list[int] = []
        win.resolve_requested.connect(resolved.append)
        win.closed.connect(lambda: closed_events.append(1))

        assert win.play(_item(1), [_cand(1)], headers_for=lambda _u: {}) is True
        assert win.enqueue(_item(2)) is True
        qapp.processEvents()

        assert mf.active_media_owner() == "portal"
        assert "portal" in captured_actions
        portal_actions = captured_actions["portal"]
        for key in ("toggle_play", "next", "previous", "toggle_mute", "stop"):
            assert key in portal_actions and callable(portal_actions[key])

        dispatch = getattr(mf, "dispatch_media_action", None)

        def _invoke(action_name: str) -> None:
            if callable(dispatch):
                assert dispatch(action_name) is True
            else:
                portal_actions[action_name]()

        # 1. toggle_play pauses then resumes.
        assert win.player.is_playing() is True
        _invoke("toggle_play")
        assert win.player.is_playing() is False
        _invoke("toggle_play")
        assert win.player.is_playing() is True

        # 2. toggle_mute toggles player mute state.
        was_muted = win.player.mute_btn.isChecked()
        _invoke("toggle_mute")
        assert win.player.mute_btn.isChecked() is (not was_muted)
        _invoke("toggle_mute")
        assert win.player.mute_btn.isChecked() is was_muted

        # 3. next / previous step queue cleanly.
        _invoke("next")
        assert [getattr(it, "vod_id", "") for it in resolved] == ["ABC-002"]
        assert win.play(_item(2), [_cand(1)], headers_for=lambda _u: {}) is True
        _invoke("previous")
        assert getattr(resolved[-1], "vod_id", "") == "ABC-001"

        # 4. stop runs stop_and_close() without emitting closed, releasing focus.
        _invoke("stop")
        qapp.processEvents()
        assert win.isVisible() is False
        assert win._item is None
        assert closed_events == []
        assert mf.active_media_owner() is None

        # 5. Guard resilience if register_media_actions is absent on media_focus module.
        monkeypatch.delattr(mf, "register_media_actions", raising=False)
        assert win.play(_item(3), [_cand(1)], headers_for=lambda _u: {}) is True
        assert mf.active_media_owner() == "portal"
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_hardware_media_keys_in_key_press_event(qapp: QApplication) -> None:
    from cozone.gui.studio import media_focus as mf

    win = _make_window(qapp)
    try:
        resolved: list[object] = []
        win.resolve_requested.connect(resolved.append)

        assert win.play(_item(1), [_cand(1)], headers_for=lambda _u: {}) is True
        assert win.enqueue(_item(2)) is True
        qapp.processEvents()
        assert win.player.is_playing() is True

        # Key_MediaTogglePlayPause toggles play <-> pause.
        QTest.keyClick(win, Qt.Key_MediaTogglePlayPause)
        assert win.player.is_playing() is False
        QTest.keyClick(win, Qt.Key_MediaTogglePlayPause)
        assert win.player.is_playing() is True

        # Auto-repeat media key events are ignored without flickering state.
        repeat_ev = QKeyEvent(QEvent.KeyPress, Qt.Key_MediaTogglePlayPause, Qt.NoModifier, "", True, 1)
        QApplication.sendEvent(win, repeat_ev)
        assert repeat_ev.isAccepted() is True
        assert win.player.is_playing() is True

        # Key_MediaPause pauses and stays paused on repeat press; Key_MediaPlay resumes and stays playing.
        QTest.keyClick(win, Qt.Key_MediaPause)
        assert win.player.is_playing() is False
        QTest.keyClick(win, Qt.Key_MediaPause)
        assert win.player.is_playing() is False

        QTest.keyClick(win, Qt.Key_MediaPlay)
        assert win.player.is_playing() is True
        QTest.keyClick(win, Qt.Key_MediaPlay)
        assert win.player.is_playing() is True

        # Key_VolumeMute toggles mute button.
        muted_before = win.player.mute_btn.isChecked()
        QTest.keyClick(win, Qt.Key_VolumeMute)
        assert win.player.mute_btn.isChecked() is (not muted_before)
        QTest.keyClick(win, Qt.Key_VolumeMute)
        assert win.player.mute_btn.isChecked() is muted_before

        # Key_MediaNext and Key_MediaPrevious step the queue.
        QTest.keyClick(win, Qt.Key_MediaNext)
        assert [getattr(it, "vod_id", "") for it in resolved] == ["ABC-002"]
        assert win.play(_item(2), [_cand(1)], headers_for=lambda _u: {}) is True
        QTest.keyClick(win, Qt.Key_MediaPrevious)
        assert getattr(resolved[-1], "vod_id", "") == "ABC-001"

        # Key_MediaStop stops & closes window and releases media focus.
        QTest.keyClick(win, Qt.Key_MediaStop)
        qapp.processEvents()
        assert win.isVisible() is False
        assert win._item is None
        assert mf.active_media_owner() is None
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_multi_candidate_position_preserving_auto_failover(qapp: QApplication) -> None:
    win = _make_window(qapp)
    try:
        statuses: list[str] = []
        win.status_message.connect(statuses.append)

        c1 = _cand(1, "1080p")
        c2 = _cand(2, "720p")
        c3 = _cand(3, "480p")
        assert win.play(_item(1), [c1, c2, c3], headers_for=lambda u: {"Referer": u}) is True
        qapp.processEvents()

        assert len(win.calls) == 1
        assert win.calls[0].url == c1.url
        assert win.calls[0].resume_ms == 0
        assert win.line_combo.currentIndex() == 0
        assert win.quality_combo.currentText() == "1080p"

        # Advance position to 184.5s, then simulate QMediaPlayer resetting position to 0 on error.
        mp = win.player._mp
        mp.setPosition(184_500)
        assert win._last_pos_ms == 184_500
        mp.pos = 0
        mp.positionChanged.emit(0)
        assert win._last_pos_ms == 184_500

        # Candidate 1 fails -> auto-failover to candidate 2 carrying 184_500 ms.
        win.player.playback_failed.emit("connection reset by peer")
        qapp.processEvents()

        assert len(win.calls) == 2
        assert win.calls[1].url == c2.url
        assert win.calls[1].resume_ms == 184_500
        assert win.calls[1].headers == {"Referer": c2.url}
        assert win._cand_index == 1
        assert win.line_combo.currentIndex() == 1
        assert win.quality_combo.currentText() == "720p"
        assert win.toast._last_message == "线路异常，已切备线"
        assert statuses[-1] == "线路异常，已切备线"
        assert win.login_btn.isHidden() is True
        assert win.host._notice_lbl.isHidden() is True

        # Advance mp.pos directly to 240_000 (> _last_pos_ms) then fail candidate 2 -> candidate 3 gets 240_000 ms.
        mp.pos = 240_000
        win.host.playback_error_classified.emit("no_online_source", "HTTP 404")
        qapp.processEvents()

        assert len(win.calls) == 3
        assert win.calls[2].url == c3.url
        assert win.calls[2].resume_ms == 240_000
        assert win._cand_index == 2
        assert win.line_combo.currentIndex() == 2
        assert win.quality_combo.currentText() == "480p"
        assert win.toast._last_message == "线路异常，已切备线"
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_auto_failover_loop_prevention_and_final_failure_surfacing(qapp: QApplication) -> None:
    win = _make_window(qapp)
    try:
        c1 = _cand(1, "1080p")
        c2 = _cand(2, "720p")
        c3 = _cand(3, "480p")

        # Start at index=1 to verify wrap-around candidate traversal (1 -> 2 -> 0 -> stop).
        assert win.play(_item(1), [c1, c2, c3], index=1, resume_ms=75_000, headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert [c.url for c in win.calls] == [c2.url]
        assert win._tried_cand_indices == {1}

        # Fail index 1 -> switches to index 2 with 75_000 ms even if it failed before advancing.
        win.player._mp.pos = 0
        win.player.playback_failed.emit("HTTP 502 Bad Gateway")
        assert [c.url for c in win.calls] == [c2.url, c3.url]
        assert win.calls[-1].resume_ms == 75_000
        assert win._tried_cand_indices == {1, 2}

        # Fail index 2 -> wraps around to untried index 0 with 75_000 ms.
        win.player._mp.pos = 0
        win.player.playback_failed.emit("HTTP 503 Service Unavailable")
        assert [c.url for c in win.calls] == [c2.url, c3.url, c1.url]
        assert win.calls[-1].resume_ms == 75_000
        assert win._tried_cand_indices == {0, 1, 2}

        # Fail index 0 -> all candidates exhausted; NO 4th play_episode call, final error stays visible!
        win.player.playback_failed.emit("HTTP 404 Not Found")
        assert len(win.calls) == 3
        assert not win.host._notice_lbl.isHidden()
        assert win.host._last_error != ""
        assert win.login_btn.isHidden() is True

        # Repeated error emissions still do not loop.
        win.host.playback_error_classified.emit("network_error", "timeout")
        assert len(win.calls) == 3

        # Fresh play() session resets _tried_cand_indices and _last_pos_ms cleanly.
        win.calls.clear()
        assert win.play(_item(2), [c1, c2], headers_for=lambda _u: {}) is True
        assert win._tried_cand_indices == {0}
        assert win._last_pos_ms == 0
        assert len(win.calls) == 1

        # Auth/session error surfaces login button immediately without wasteful failover loops.
        win.host.playback_error_classified.emit("session_expired", "HTTP 401")
        assert len(win.calls) == 1
        assert win.login_btn.isHidden() is False
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_privacy_queue_and_single_row_toolbar_zero_regression(
    qapp: QApplication,
    _isolated_env: Path,
) -> None:
    win = _make_window(qapp)
    try:
        # 1. Privacy lock: non-code explicit title never leaks to OS window titlebar.
        unsafe = _item(9, code="", title="Explicit Sensitive Title Must Stay Off OS Titlebar")
        assert win.play(unsafe, [_cand(1, "1080p"), _cand(2, "720p")], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        assert win.windowTitle() == "播放窗口"

        # Coded item displays clean code only.
        coded = _item(1, code="HMN-916", title="秘密标题")
        assert win.play(coded, [_cand(1, "1080p"), _cand(2, "720p")], headers_for=lambda _u: {}) is True
        assert win.enqueue(_item(2, code="ABC-002", title="秘密标题二")) is True
        qapp.processEvents()
        assert win.windowTitle() == "HMN-916"

        # 2. Queue item & remove controls preserved.
        queue_btns = win.panel.findChildren(QPushButton, "dbPlayerQueueItem")
        remove_btns = win.panel.findChildren(QPushButton, "dbPlayerQueueRemove")
        assert len(queue_btns) == 2
        assert len(remove_btns) == 1

        # 3. Exact 11 tool_row buttons, single-row fit at 720x480, tooltips <= 20 chars.
        win.resize(720, 480)
        win.show()
        qapp.processEvents()

        expected_names = {
            "dbPlayerAb",
            "dbPlayerStep",
            "dbPlayerStepBack",
            "dbPlayerRotate",
            "dbPlayerMirror",
            "dbPlayerSleep",
            "dbPlayerRemember",
            "dbPlayerOnTop",
            "dbPlayerHelp",
            "dbPlayerPanel",
            "dbPlayerLogin",
        }
        all_btns = win.tool_row.findChildren(QPushButton)
        assert {b.objectName() for b in all_btns} == expected_names
        visible_btns = [b for b in all_btns if not b.isHidden()]
        assert len(visible_btns) == 10
        ys = [b.geometry().y() for b in visible_btns]
        assert max(ys) - min(ys) <= 4
        for btn in visible_btns:
            assert win.tool_row.rect().contains(btn.geometry())
            assert len(re.sub(r"\s+", "", btn.toolTip())) <= 20

        # 4. Clean teardown: zero active timers and zero code/title leakage on disk.
        win.stop_and_close()
        qapp.processEvents()
        assert [t for t in win.findChildren(QTimer) if t.isActive()] == []

        win.shutdown()
        qapp.processEvents()
        assert [t for t in win.findChildren(QTimer) if t.isActive()] == []

        for file_path in _isolated_env.rglob("*"):
            if file_path.is_file():
                txt = file_path.read_text(encoding="utf-8", errors="replace")
                assert "HMN-916" not in txt
                assert "秘密标题" not in txt
                assert "Explicit Sensitive Title" not in txt
    finally:
        win.shutdown()
        _flush_qt(qapp)


def _make_unmonkeypatched_window(qapp: QApplication, monkeypatch: pytest.MonkeyPatch):
    """Create a JavdbPlayerWindow using REAL un-monkeypatched player.play_episode with offline FakeMp + proxy stub."""
    from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow

    win = JavdbPlayerWindow(lambda: None)
    fake_mp = _FakeMp(win.player)
    win.player._mp = fake_mp
    reg_urls: list[str] = []

    def _fake_register(url: str, **_kw) -> str:
        reg_urls.append(str(url))
        return f"http://127.0.0.1:49999/stream/tok{len(reg_urls)}/index.m3u8"

    monkeypatch.setattr(win.player._proxy, "register_stream", _fake_register)
    monkeypatch.setattr(win.player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(win.player._proxy, "stop", lambda *_a, **_kw: None)
    win.registered_urls = reg_urls  # type: ignore[attr-defined]
    return win


def test_unmonkeypatched_play_episode_preserves_portal_actions_across_switch_and_failover(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import media_focus as mf

    win = _make_unmonkeypatched_window(qapp, monkeypatch)
    try:
        assert "play_episode" not in win.player.__dict__

        resolved: list[object] = []
        win.resolve_requested.connect(resolved.append)

        c1 = _cand(1, "1080p")
        c2 = _cand(2, "720p")
        c3 = _cand(3, "480p")
        assert win.play(_item(1), [c1, c2, c3], headers_for=lambda _u: {}) is True
        assert win.enqueue(_item(2)) is True
        qapp.processEvents()
        assert mf.active_media_owner() == "portal"
        assert win.registered_urls == [c1.url]

        # 1. Manual line switch via _switch(1) calls real play_episode -> portal actions stay authoritative.
        win._switch(1)
        qapp.processEvents()
        assert win.registered_urls == [c1.url, c2.url]
        assert mf.active_media_owner() == "portal"
        assert mf.dispatch_media_action("next") is True
        assert [getattr(it, "vod_id", "") for it in resolved] == ["ABC-002"]

        # 2. Candidate auto-failover (index 1 -> index 2) calls real play_episode -> portal actions stay authoritative.
        win.player._mp.setPosition(135_000)
        win.host.playback_error_classified.emit("network_error", "upstream reset")
        qapp.processEvents()
        assert win.registered_urls == [c1.url, c2.url, c3.url]
        assert win._cand_index == 2

        # PiP pause forwarding stays preserved on portal's pause callback.
        monkeypatch.setattr(win.player, "video_sink", lambda: QObject())
        win.toggle_pip()
        qapp.processEvents()
        assert win._pip is not None and win._pip.is_active is True
        pip_paused: list[int] = []
        monkeypatch.setattr(win._pip, "pause_if_playing", lambda: pip_paused.append(1))
        win.pause_if_playing()
        assert pip_paused == [1]
        win._restore_from_pip()
        qapp.processEvents()

        # 3. Internal same-line retry play_episode(..., _is_retry=True) also preserves portal's stop_and_close.
        assert win.player.play_episode(
            win.player._cur_item,
            win.player._cur_route,
            win.player._cur_episode,
            resume_ms=135_000,
            _is_retry=True,
        ) is True
        qapp.processEvents()

        # 4. dispatch_media_action("stop") runs stop_and_close(), hides window, clears _item, and releases focus!
        assert mf.dispatch_media_action("stop") is True
        qapp.processEvents()
        assert win.isVisible() is False
        assert win._item is None
        assert mf.active_media_owner() is None
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_media_keys_delegate_to_other_active_owner_when_paused_portal_focused(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import media_focus as mf

    win = _make_unmonkeypatched_window(qapp, monkeypatch)
    try:
        portal_resolved: list[object] = []
        win.resolve_requested.connect(portal_resolved.append)

        assert win.play(_item(1), [_cand(1)], headers_for=lambda _u: {}) is True
        assert win.enqueue(_item(2)) is True
        qapp.processEvents()
        assert mf.active_media_owner() == "portal"
        assert win.player.is_playing() is True

        # Music claims global media focus, automatically pausing Portal.
        music_dispatched: list[str] = []
        mf.claim_media_focus("music", lambda: music_dispatched.append("music_paused"))
        mf.register_media_actions(
            "music",
            {
                "toggle_play": lambda: music_dispatched.append("toggle_play"),
                "play": lambda: music_dispatched.append("play"),
                "pause": lambda: music_dispatched.append("pause"),
                "next": lambda: music_dispatched.append("next"),
                "previous": lambda: music_dispatched.append("previous"),
                "toggle_mute": lambda: music_dispatched.append("toggle_mute"),
                "stop": lambda: music_dispatched.append("stop"),
            },
        )
        assert mf.active_media_owner() == "music"
        assert win.player.is_playing() is False

        # Send hardware media keys to BOTH focused JavdbPlayerWindow and its child player widget.
        key_sequence = (
            (Qt.Key_MediaNext, "next"),
            (Qt.Key_MediaPrevious, "previous"),
            (Qt.Key_MediaTogglePlayPause, "toggle_play"),
            (Qt.Key_MediaPlay, "play"),
            (Qt.Key_MediaPause, "pause"),
            (Qt.Key_VolumeMute, "toggle_mute"),
            (Qt.Key_MediaStop, "stop"),
        )
        for target in (win, win.player):
            music_dispatched.clear()
            for qt_key, expected_action in key_sequence:
                QTest.keyClick(target, qt_key)
                qapp.processEvents()
                assert music_dispatched[-1] == expected_action
                assert mf.active_media_owner() == "music"
                assert win.player.is_playing() is False
                assert win._item is not None
                assert portal_resolved == []
            assert music_dispatched == [act for _, act in key_sequence]
    finally:
        win.shutdown()
        _flush_qt(qapp)

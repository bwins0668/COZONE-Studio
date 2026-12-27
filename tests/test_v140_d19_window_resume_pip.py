"""v1.4.0 D19 regression suite: StudioWindow Live resume auto-play, MiniPill & OmniBar
split-resume wiring, minimize-to-MiniPiP auto-handoff/restore, empty-queue pause guard,
and QMenu/QDialog deleteLater + static hygiene verification.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from cozone.core.global_resume_hub import ResumeEntry
from cozone.core.live_catalog import FEATURED_LIVE_CHANNELS, LiveChannel
from cozone.core.scheduler import QUEUED, RUNNING
from cozone.core.settings import Settings
from cozone.core.task_state import TaskSpec, TaskState
from cozone.gui.studio import window as window_mod
from tests.test_v091_copy_guard import brand_violations, hype_violations, tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
WINDOW_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "window.py"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


class _FakeSink(QObject):
    videoFrameChanged = Signal(object)


class _FakeVideoPlayer(QWidget):
    playback_generation_changed = Signal(int)

    def __init__(self, title: str = "测试视频", *, playing: bool = True, has_sink: bool = True, parent=None):
        super().__init__(parent)
        self.now_lbl = QLabel(title, self)
        self._playing = bool(playing)
        self._sink = _FakeSink(self) if has_sink else None
        self._generation = 1
        self.pause_calls = 0

    def is_playing(self) -> bool:
        return self._playing

    def video_sink(self):
        return self._sink

    def pause_if_playing(self) -> None:
        self.pause_calls += 1
        self._playing = False

    def toggle_play(self) -> None:
        self._playing = not self._playing


class _FakeLivePage(QWidget):
    fullscreen_requested = Signal(bool)
    live_nav_mode_changed = Signal(str)
    pip_requested = Signal()

    def __init__(self, _host, parent=None):
        super().__init__(parent)
        self._channels: list[LiveChannel] = []
        self._visible_channels: list[LiveChannel] = []
        self._current_channel: LiveChannel | None = None
        self._last_watched: LiveChannel | None = None
        self._last_watched_snap: dict | None = None
        self._player: _FakeVideoPlayer | None = None
        self._player_generation: int = 1
        self._pip_keep_alive: bool = False
        self.played_channels: list[LiveChannel] = []
        self.played_keys: list[str] = []
        self.restore_calls: list[bool] = []
        self.scroll_calls: int = 0
        self.stop_calls: int = 0
        self.pause_calls: int = 0
        self.fullscreen_modes: list[bool] = []
        self.radio_mode: bool = False

    def show_home_view(self) -> None:
        pass

    def show_favorites_view(self) -> None:
        pass

    def show_sources_view(self) -> None:
        pass

    def set_fullscreen_mode(self, active: bool) -> None:
        self.fullscreen_modes.append(bool(active))

    def _is_radio_channel(self, _ch) -> bool:
        return bool(self.radio_mode)

    def play_channel(self, channel: LiveChannel, *, use_cache: bool = True) -> None:
        del use_cache
        self._current_channel = channel
        self.played_channels.append(channel)

    def _play_channel_by_key(self, key: str) -> None:
        self.played_keys.append(str(key))

    def scroll_to_current_channel(self) -> None:
        self.scroll_calls += 1

    def last_watched_channel(self) -> LiveChannel | None:
        return self._last_watched

    def last_watched_channel_snapshot(self) -> dict | None:
        return dict(self._last_watched_snap) if isinstance(self._last_watched_snap, dict) else None

    def restore_last_watched_channel(self, *, auto_play: bool = False) -> LiveChannel | None:
        self.restore_calls.append(bool(auto_play))
        if self._last_watched is not None and auto_play:
            self.play_channel(self._last_watched)
        return self._last_watched

    def stop_playback(self) -> None:
        self.stop_calls += 1
        if self._player is not None:
            self._player._playing = False

    def pause_if_playing(self) -> None:
        self.pause_calls += 1
        if self._player is not None:
            self._player.pause_if_playing()

    def shutdown(self) -> None:
        pass


class _FakeCinemaPage(QWidget):
    fullscreen_requested = Signal(bool)
    download_links_requested = Signal(str)
    watchlist_badge_changed = Signal(int)
    section_changed = Signal(str)
    pip_requested = Signal()

    def __init__(self, _host, parent=None):
        super().__init__(parent)
        self._watch_built = True
        self._pip_keep_alive = False
        self._player_win = None
        self.player: _FakeVideoPlayer | None = None
        self.resumed_entries: list[object] = []
        self.pause_calls: int = 0
        self.stop_calls: int = 0
        self.fullscreen_modes: list[bool] = []
        self.sections: list[str] = []

    def set_section(self, section: str) -> None:
        self.sections.append(section)

    def set_fullscreen_mode(self, active: bool) -> None:
        self.fullscreen_modes.append(bool(active))

    def _resume_history_entry(self, entry) -> None:
        self.resumed_entries.append(entry)

    def pause_if_playing(self) -> None:
        self.pause_calls += 1
        if self.player is not None:
            self.player.pause_if_playing()

    def stop_and_cancel_playback(self) -> None:
        self.stop_calls += 1
        if self.player is not None:
            self.player._playing = False

    def shutdown(self) -> None:
        pass


@pytest.fixture
def studio(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(window_mod, "LiveHubPage", _FakeLivePage)
    monkeypatch.setattr(window_mod, "CinemaHubPage", _FakeCinemaPage)
    monkeypatch.setattr(window_mod.StudioWindow, "_setup_tray", lambda _self: None)
    monkeypatch.setattr(window_mod.StudioWindow, "_setup_net_recovery", lambda _self: None)

    s = Settings()
    s.out_dir = str(tmp_path / "dl")
    s.check_updates = False
    win = window_mod.StudioWindow(s, start_in_tray=False, resume_restored=False)
    win.show()
    _flush(qapp)
    try:
        yield win
    finally:
        win.quit_app(force=True)
        win.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 1. Live Resume Auto-Play in _on_global_resume_requested
# ---------------------------------------------------------------------------


def test_live_resume_autoplays_full_last_watched_channel_dict(studio, qapp: QApplication) -> None:
    entry = ResumeEntry(
        workspace="live",
        item_id="cctv-1-hd",
        title="CCTV-1 综合",
        subtitle="中国 · 综合",
        progress_label="上次频道",
        position_value=0.0,
        updated_at=5000.0,
        payload={
            "target_page": "live_home",
            "channel_key": "cctv-1-hd",
            "last_watched_channel": {
                "key": "cctv-1-hd",
                "active_line_key": "cctv-1-line2",
                "name": "CCTV-1 综合",
                "provider": "央视频",
                "country": "中国",
                "language": "中文",
                "category": "综合",
                "group": "央视",
                "url": "https://live.example.com/cctv1/line2.m3u8",
                "backup_urls": ["https://bak.example.com/cctv1.m3u8"],
                "source_type": "hls",
                "logo": "https://img.example.com/cctv1.png",
                "tvg_id": "CCTV1.cn",
                "watched_at": 5000.0,
            },
        },
    )

    studio._on_global_resume_requested(entry)
    _flush(qapp)

    assert studio._current_workspace == "live"
    assert studio._current_page == "live_home"
    assert studio.page_live is not None
    assert len(studio.page_live.played_channels) == 1
    played = studio.page_live.played_channels[0]
    assert isinstance(played, LiveChannel)
    assert played.key == "cctv-1-line2"
    assert played.name == "CCTV-1 综合"
    assert played.url == "https://live.example.com/cctv1/line2.m3u8"
    assert played.source_type == "hls"
    assert played.backup_urls == ("https://bak.example.com/cctv1.m3u8",)
    assert played.group == "央视"
    assert played.logo == "https://img.example.com/cctv1.png"
    assert studio.page_live.scroll_calls == 1


def test_live_resume_autoplays_flat_stream_url_and_loaded_and_legacy_fallbacks(studio, qapp: QApplication) -> None:
    # A) Flat channel_id + stream_url payload
    flat_entry = {
        "workspace": "live",
        "item_id": "flat-ch-1",
        "title": "NHK World",
        "payload": {
            "channel_id": "flat-ch-1",
            "stream_url": "https://nhk.example.com/live/index.m3u8",
            "category": "新闻",
        },
    }
    studio._on_global_resume_requested(flat_entry)
    assert studio._current_workspace == "live"
    assert len(studio.page_live.played_channels) == 1
    assert studio.page_live.played_channels[-1].key == "flat-ch-1"
    assert studio.page_live.played_channels[-1].url == "https://nhk.example.com/live/index.m3u8"

    # B) Loaded channel match in page_live._channels when payload only carries channel_key
    loaded_ch = LiveChannel(
        key="loaded-ch-9",
        name="凤凰中文",
        provider="公开源",
        country="中国香港",
        language="中文",
        category="资讯",
        url="https://phoenix.example.com/stream.m3u8",
        source_type="hls",
    )
    studio.page_live._channels = [loaded_ch]
    studio._on_global_resume_requested(
        ResumeEntry(
            workspace="live",
            item_id="loaded-ch-9",
            title="凤凰中文",
            subtitle="中国香港",
            progress_label="上次频道",
            position_value=0.0,
            updated_at=5100.0,
            payload={"channel_key": "loaded-ch-9"},
        )
    )
    assert studio.page_live.played_channels[-1] is loaded_ch

    # C) Legacy Wave-1 payload without url falls back cleanly to page_live.last_watched_channel
    lw_ch = LiveChannel(
        key="persisted-ch-7",
        name="东方卫视",
        provider="公开源",
        country="中国",
        language="中文",
        category="卫视",
        url="https://dragon.example.com/live.m3u8",
        source_type="hls",
    )
    studio.page_live._channels = []
    studio.page_live._last_watched = lw_ch
    studio.page_live._last_watched_snap = {"key": "persisted-ch-7"}
    studio._on_global_resume_requested(
        ResumeEntry(
            workspace="live",
            item_id="persisted-ch-7",
            title="东方卫视",
            subtitle="卫视",
            progress_label="上次频道",
            position_value=0.0,
            updated_at=5200.0,
            payload={"channel_key": "persisted-ch-7"},
        )
    )
    assert studio.page_live.restore_calls == [True]
    assert studio.page_live.played_channels[-1] is lw_ch

    # D) Builtin catalog channel lookup when page_live._channels and last_watched are empty
    if FEATURED_LIVE_CHANNELS:
        builtin = FEATURED_LIVE_CHANNELS[0]
        studio.page_live._last_watched = None
        studio.page_live._last_watched_snap = None
        studio._on_global_resume_requested(
            ResumeEntry(
                workspace="live",
                item_id=builtin.key,
                title=builtin.name,
                subtitle=builtin.category,
                progress_label="上次频道",
                position_value=0.0,
                updated_at=5300.0,
                payload={"channel_key": builtin.key},
            )
        )
        assert studio.page_live.played_channels[-1].key == builtin.key


# ---------------------------------------------------------------------------
# 2. MiniPill resume_requested & OmniBar direct split-resume wiring
# ---------------------------------------------------------------------------


def test_minipill_resume_requested_wired_to_global_resume(studio, qapp: QApplication) -> None:
    pill = studio.mini_pill
    live_entry = ResumeEntry(
        workspace="live",
        item_id="pill-live-1",
        title="CCTV-5 体育",
        subtitle="体育",
        progress_label="上次频道",
        position_value=0.0,
        updated_at=6000.0,
        payload={
            "last_watched_channel": {
                "key": "pill-live-1",
                "name": "CCTV-5 体育",
                "url": "https://sports.example.com/cctv5.m3u8",
                "source_type": "hls",
            }
        },
    )
    pill.resume_requested.emit(live_entry)
    _flush(qapp)

    assert studio._current_workspace == "live"
    assert len(studio.page_live.played_channels) == 1
    assert studio.page_live.played_channels[0].key == "pill-live-1"

    cinema_entry = ResumeEntry(
        workspace="cinema",
        item_id="cinema:dune",
        title="沙丘",
        subtitle="第 1 集",
        progress_label="15:00 / 90:00",
        position_value=900.0,
        updated_at=6100.0,
        payload={"item_key": "cinema:dune", "title": "沙丘", "position_ms": 900_000},
    )
    pill.resume_requested.emit(cinema_entry)
    _flush(qapp)
    assert studio._current_workspace == "cinema"
    assert len(studio.page_cinema.resumed_entries) == 1
    assert studio.page_cinema.resumed_entries[0].item_key == "cinema:dune"


def test_omnibar_split_direct_resume_safe_getattr_wiring(studio, qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    # Wave 1 standalone: existing resume_requested works cleanly without extra split signal
    entry_a = ResumeEntry(
        workspace="live",
        item_id="omni-live-a",
        title="频道A",
        subtitle="直播",
        progress_label="上次频道",
        position_value=0.0,
        updated_at=6200.0,
        payload={"url": "https://example.com/a.m3u8", "channel_key": "omni-live-a"},
    )
    studio.omnibar.resume_requested.emit(entry_a)
    _flush(qapp)
    assert studio.page_live.played_channels[-1].key == "omni-live-a"

    # Wave 2 D16 compatibility: attach optional direct_resume_requested signal (both with arg & 0-arg)
    class _SplitSigRelay(QObject):
        direct_resume_requested = Signal(object)
        split_resume_requested = Signal()

    relay = _SplitSigRelay(studio.omnibar)
    monkeypatch.setattr(studio.omnibar, "direct_resume_requested", relay.direct_resume_requested, raising=False)
    monkeypatch.setattr(studio.omnibar, "split_resume_requested", relay.split_resume_requested, raising=False)
    entry_b = ResumeEntry(
        workspace="live",
        item_id="omni-live-b",
        title="频道B",
        subtitle="直播",
        progress_label="上次频道",
        position_value=0.0,
        updated_at=6300.0,
        payload={"url": "https://example.com/b.m3u8", "channel_key": "omni-live-b"},
    )
    monkeypatch.setattr(studio.omnibar, "resume_entries", lambda: (entry_b,))

    studio._wire_omnibar_resume_signals()
    studio._wire_omnibar_resume_signals()  # idempotent: must not double-connect

    before = len(studio.page_live.played_channels)
    relay.direct_resume_requested.emit(entry_b)
    _flush(qapp)
    assert len(studio.page_live.played_channels) == before + 1
    assert studio.page_live.played_channels[-1].key == "omni-live-b"

    # 0-arg split signal falls back cleanly to omnibar.resume_entries()[0]
    relay.split_resume_requested.emit()
    _flush(qapp)
    assert len(studio.page_live.played_channels) == before + 2
    assert studio.page_live.played_channels[-1].key == "omni-live-b"


# ---------------------------------------------------------------------------
# 3. Minimize Auto-PiP Handoff & Restore Auto-Exit
# ---------------------------------------------------------------------------


def test_minimize_auto_pip_handoff_and_restore_for_active_live_video(
    studio, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio.switch_workspace("live", target_page="live_home")
    player = _FakeVideoPlayer("CCTV-4 中文国际", playing=True, has_sink=True, parent=studio.page_live)
    studio.page_live._player = player
    studio.page_live._player_generation = 3

    minimized = {"v": False}
    monkeypatch.setattr(studio, "isMinimized", lambda: minimized["v"])

    # Minimize while actively playing Live video -> auto-PiP activates & playback stays alive
    minimized["v"] = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    _flush(qapp)

    assert studio._auto_pip_active is True
    assert studio._auto_pip_workspace == "live"
    assert studio._pip_window is not None and studio._pip_window.is_active is True
    assert studio._pip_window.owner_workspace == "live"
    assert studio._pip_window.title_lbl.text() == "CCTV-4 中文国际"
    assert studio.page_live._pip_keep_alive is True
    assert studio.page_live.stop_calls == 0
    assert player.is_playing() is True

    # Restore (un-minimize) -> auto-PiP exits cleanly & playback stays active on main stage
    minimized["v"] = False
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    _flush(qapp)

    assert studio._auto_pip_active is False
    assert studio._auto_pip_workspace == ""
    assert studio._pip_window.is_active is False
    assert studio.page_live._pip_keep_alive is False
    assert studio.page_live.stop_calls == 0
    assert player.is_playing() is True


def test_minimize_auto_pip_handoff_for_embedded_cinema_and_skips_standalone(
    studio, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio.switch_workspace("cinema", target_page="cinema_watch")
    player = _FakeVideoPlayer("星际穿越 · 第01集", playing=True, has_sink=True, parent=studio.page_cinema)
    studio.page_cinema.player = player
    studio.page_cinema._player_win = None  # Embedded in-window stage

    minimized = {"v": False}
    monkeypatch.setattr(studio, "isMinimized", lambda: minimized["v"])

    # Minimize with embedded Cinema stage playing -> auto-PiP activates, NOT paused
    minimized["v"] = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    _flush(qapp)

    assert studio._auto_pip_active is True
    assert studio._auto_pip_workspace == "cinema"
    assert studio._pip_window is not None and studio._pip_window.is_active is True
    assert studio._pip_window.owner_workspace == "cinema"
    assert studio.page_cinema.pause_calls == 0
    assert player.is_playing() is True

    # Restore -> auto-PiP exits cleanly, video continues on main stage
    minimized["v"] = False
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    _flush(qapp)

    assert studio._auto_pip_active is False
    assert studio._pip_window.is_active is False
    assert studio.page_cinema.pause_calls == 0
    assert player.is_playing() is True

    # Standalone CinemaPlayerWindow visible -> minimizing StudioWindow must NOT spawn auto-PiP
    studio.page_cinema._player_win = SimpleNamespace(
        _shut=False,
        is_standalone=True,
        isVisible=lambda: True,
        isWindow=lambda: True,
    )
    minimized["v"] = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    _flush(qapp)
    assert studio._auto_pip_active is False
    assert studio._pip_window.is_active is False


def test_minimize_never_spawns_pip_when_paused_idle_or_radio(
    studio, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    minimized = {"v": False}
    monkeypatch.setattr(studio, "isMinimized", lambda: minimized["v"])

    # 1) Live paused
    studio.switch_workspace("live", target_page="live_home")
    paused_live = _FakeVideoPlayer("CCTV-1", playing=False, has_sink=True, parent=studio.page_live)
    studio.page_live._player = paused_live
    minimized["v"] = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._auto_pip_active is False
    assert studio._pip_window is None or not studio._pip_window.is_active
    assert studio.page_live.stop_calls >= 1

    # 2) Live playing radio-only channel
    minimized["v"] = False
    radio_live = _FakeVideoPlayer("中国之声", playing=True, has_sink=True, parent=studio.page_live)
    studio.page_live._player = radio_live
    studio.page_live._current_channel = LiveChannel(
        key="radio-cnr1",
        name="中国之声",
        provider="央广",
        country="中国",
        language="中文",
        category="电台",
        url="https://radio.example.com/cnr1.mp3",
        source_type="stream",
    )
    studio.page_live.radio_mode = True
    minimized["v"] = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._auto_pip_active is False
    assert studio._pip_window is None or not studio._pip_window.is_active
    studio.page_live.radio_mode = False

    # 3) Cinema idle / no video_sink
    minimized["v"] = False
    studio.switch_workspace("cinema", target_page="cinema_watch")
    studio.page_cinema.player = _FakeVideoPlayer("空闲", playing=True, has_sink=False, parent=studio.page_cinema)
    minimized["v"] = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._auto_pip_active is False
    assert studio._pip_window is None or not studio._pip_window.is_active


def test_minimize_respects_explicit_user_closed_pip_and_preserves_manual_pip(
    studio, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    minimized = {"v": False}
    monkeypatch.setattr(studio, "isMinimized", lambda: minimized["v"])

    studio.switch_workspace("live", target_page="live_home")
    player = _FakeVideoPlayer("CCTV-13 新闻", playing=True, has_sink=True, parent=studio.page_live)
    studio.page_live._player = player
    studio.page_live._player_generation = 7

    # Minimize -> enters auto-PiP
    minimized["v"] = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._auto_pip_active is True
    assert studio._pip_window.is_active is True

    # User explicitly closes PiP -> stops playback and records user dismissal
    studio._pip_window._emit_close()
    _flush(qapp)
    assert studio._auto_pip_active is False
    assert studio._pip_window.is_active is False
    assert studio.page_live.stop_calls == 1
    assert studio._pip_user_closed_ws == "live"

    # Even if player is mocked active on same generation, re-minimizing respects explicit close
    player._playing = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._auto_pip_active is False
    assert studio._pip_window.is_active is False

    # Restore stays closed
    minimized["v"] = False
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._auto_pip_active is False
    assert studio._pip_window.is_active is False

    # New playback generation clears dismissal so auto-PiP works again
    player._playing = True
    studio.page_live._player_generation = 8
    minimized["v"] = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._auto_pip_active is True
    assert studio._pip_window.is_active is True

    # Exit auto-PiP, then test manual PiP preserved across minimize -> restore
    minimized["v"] = False
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._pip_window.is_active is False

    studio._toggle_pip("live")
    assert studio._pip_window.is_active is True
    assert studio._auto_pip_active is False

    minimized["v"] = True
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._auto_pip_active is False
    assert studio._pip_window.is_active is True

    minimized["v"] = False
    studio.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert studio._auto_pip_active is False
    assert studio._pip_window.is_active is True  # Manual PiP stays open!


# ---------------------------------------------------------------------------
# 4. Empty-Queue Pause Banner State Propagation & QMenu/QDialog deleteLater
# ---------------------------------------------------------------------------


def test_empty_queue_never_shows_paused_prompt_across_window_omnibar_minipill_and_transfers(
    studio, qapp: QApplication, tmp_path: Path
) -> None:
    pill = studio.mini_pill
    studio.sched.tasks.clear()
    studio.host.set_paused(True)
    studio._refresh_shell_badges()
    _flush(qapp)

    # Empty queue (queued == 0 and running == 0): OmniBar & MiniPill & TransfersPage must NOT show paused prompt
    assert studio.omnibar.speed_btn.isHidden()
    assert "队列已暂停" not in pill.speed_lbl.text()
    assert "已暂停" not in pill.state_badge.text()

    studio.switch_page("transfers")
    _flush(qapp)
    assert studio.page_transfers.pause_banner.isHidden()

    # Non-empty queue (queued == 1): paused prompt DOES propagate normally
    t_q = TaskState(
        spec=TaskSpec(url="https://example.com/v1.mp4", platform="sites", kind="single", out_dir=str(tmp_path)),
        status=QUEUED,
    )
    studio.sched.tasks[t_q.id] = t_q
    studio.host.tasks_updated.emit()
    studio.host.status_changed.emit()
    _flush(qapp)

    assert not studio.omnibar.speed_btn.isHidden()
    assert "暂停" in studio.omnibar.speed_btn.text()
    assert pill.speed_lbl.text() == "队列已暂停"
    assert not studio.page_transfers.pause_banner.isHidden()

    # Removing the queued task back to queued == 0 and running == 0 clears paused prompts immediately
    studio.sched.tasks.clear()
    studio.host.tasks_updated.emit()
    studio.host.status_changed.emit()
    _flush(qapp)

    assert studio.omnibar.speed_btn.isHidden()
    assert "队列已暂停" not in pill.speed_lbl.text()
    assert studio.page_transfers.pause_banner.isHidden()

    # Running task with paused queue keeps paused indicator active
    t_r = TaskState(
        spec=TaskSpec(url="https://example.com/v2.mp4", platform="sites", kind="single", out_dir=str(tmp_path)),
        status=RUNNING,
    )
    studio.sched.tasks[t_r.id] = t_r
    studio._refresh_shell_badges()
    _flush(qapp)
    assert pill.speed_lbl.text() == "队列已暂停"


def test_tray_qmenu_and_dialogs_call_delete_later(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(window_mod, "LiveHubPage", _FakeLivePage)
    monkeypatch.setattr(window_mod, "CinemaHubPage", _FakeCinemaPage)
    monkeypatch.setattr(window_mod.StudioWindow, "_setup_net_recovery", lambda _self: None)
    monkeypatch.setattr(window_mod.QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    monkeypatch.setattr(window_mod.QSystemTrayIcon, "show", lambda _self: None)

    deleted_flags = {"menu": 0, "accounts": 0}
    orig_menu_cls = window_mod.QMenu

    class _TrackedMenu(orig_menu_cls):
        def deleteLater(self) -> None:  # noqa: N802
            deleted_flags["menu"] += 1
            super().deleteLater()

    class _FakeAccountsDialog:
        def __init__(self, _host, _parent, focus_platform: str = ""):
            self.focus_platform = focus_platform

        def exec(self) -> int:
            return 0

        def deleteLater(self) -> None:  # noqa: N802
            deleted_flags["accounts"] += 1

    monkeypatch.setattr(window_mod, "QMenu", _TrackedMenu)
    monkeypatch.setattr(window_mod, "AccountsDialog", _FakeAccountsDialog)

    s = Settings()
    s.out_dir = str(tmp_path / "dl")
    s.check_updates = False
    win = window_mod.StudioWindow(s, start_in_tray=False, resume_restored=False)
    try:
        assert win._tray_menu is not None
        win.open_accounts("bilibili")
        assert deleted_flags["accounts"] == 1
    finally:
        win.shutdown()
        win.deleteLater()
        _flush(qapp)

    assert deleted_flags["menu"] >= 1
    assert win._tray_menu is None


def test_window_py_static_hygiene_no_hex_lf_tooltips_and_deletelater() -> None:
    raw = WINDOW_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "window.py must not have UTF-8 BOM"
    assert b"\r\n" not in raw, "window.py must use pure LF line endings"
    src = raw.decode("utf-8")

    hex_hits = re.findall(r"#[0-9a-fA-F]{6}\b", src)
    assert hex_hits == [], f"window.py contains hardcoded hex colors: {hex_hits}"

    tree = ast.parse(src)
    assert tooltip_violations("studio/window.py", tree) == []
    assert hype_violations("studio/window.py", tree) == []
    assert brand_violations("studio/window.py", tree) == []

    # Verify QMenu / Dialog instantiations in window.py are paired with deleteLater()
    assert "self._tray_menu = menu" in src
    assert "tray_menu.deleteLater()" in src
    assert src.count("dlg.deleteLater()") >= 3

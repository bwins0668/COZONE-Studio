"""v1.4.0 D08 regression suite:
- Sub-1.5s dead-stream backup failover (bypass 6-10s FFmpeg remux on HTTP 4xx/5xx & timeout when backup exists;
  still allow remux on codec-only errors or when no untried backup route remains)
- Native right-stage playback control bar (Play/Pause, Volume, Mute unified with M key, Route Switch Pill, PiP, Fullscreen)
- Top-level Qt.Tool fullscreen overlays (_fs_drawer & _keypad_osd), Esc closes drawer before exiting fullscreen,
  auto-close drawer on pick, 180ms debounced arrow-key focus prewarm, PageUp / PageDown / Ctrl+Wheel channel zapping
- Zero main-thread stalls: stop_recording_async (both D09 interface & FnWorker fallback), async local M3U drag-drop/import,
  async 37,702-channel search index build with instant progressive fallback while warming
- Hygiene: 0 WebEngine, 0 bare/broad except, 0 hardcoded #hex, <=20-char tooltips, QMenu deleteLater(), 11 QTimers,
  WCAG >= 4.5:1 contrast & zero DPI clipping in obsidian & alabaster
"""
from __future__ import annotations

import ast
from concurrent.futures import Future
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent, QFont, QFontMetrics, QKeyEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QLabel,
    QPushButton,
    QWidget,
)

from cozone.core import live_ffmpeg_bridge as bridge_mod
from cozone.core.famelack_catalog import get_famelack_channels
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import LiveEpgService
from cozone.core.live_health import LiveHealthStatus, LiveHealthStore
from cozone.gui.studio import page_live as page_live_mod
from cozone.gui.studio.cinema_player import CinemaPlayerWidget
from cozone.gui.studio.live_list_view import ChannelSearchIndex, LiveChannelDelegate, contrast_ratio
from cozone.gui.studio.page_live import LiveHubPage
from cozone.gui.studio.theme import studio_theme
from tests.qt_helpers import qapp as _shared_qapp

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _wait_until(app: QApplication, predicate, timeout_ms: int = 4000) -> None:
    elapsed = 0
    while not predicate() and elapsed < timeout_ms:
        QTest.qWait(15)
        app.processEvents()
        elapsed += 15
    assert predicate(), f"Condition did not become True within {timeout_ms}ms"


def _fmt_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")


class _Host:
    def __init__(self, out_dir: str = "") -> None:
        self.s = SimpleNamespace(proxy_for=lambda _name: "", out_dir=out_dir)

    def analyse_text(self, text: str) -> dict:
        return {"count": 0, "text": text}


class _SignalStub:
    def __init__(self) -> None:
        self._slots: list = []

    def connect(self, slot) -> None:
        if slot not in self._slots:
            self._slots.append(slot)

    def disconnect(self, slot=None) -> None:
        if slot is None:
            self._slots.clear()
        elif slot in self._slots:
            self._slots.remove(slot)

    def emit(self, *args) -> None:
        for slot in list(self._slots):
            slot(*args)


class _MockD08Player(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.playback_generation_changed = _SignalStub()
        self.live_playback_started = _SignalStub()
        self.live_playback_failed = _SignalStub()
        self.playback_failed = _SignalStub()
        self.live_media_info_changed = _SignalStub()
        self.live_remux_started = _SignalStub()
        self.fullscreen_toggled = _SignalStub()
        self.previous_channel_requested = _SignalStub()
        self.next_channel_requested = _SignalStub()
        self.channel_list_requested = _SignalStub()
        self.fullscreen_drawer_requested = _SignalStub()
        self.status_message = _SignalStub()
        self.live_line_selected = _SignalStub()
        self.pip_requested = _SignalStub()
        self.record_toggled = _SignalStub()
        self._live_mode = True
        self._remux_retried = False
        self._playback_generation = 0
        self._recorder = None
        self.record_btn = QPushButton("录制", self)
        self.mute_btn = QPushButton("", self)
        self.mute_btn.setCheckable(True)
        self.played_urls: list[str] = []
        self.played_titles: list[str] = []
        self.prewarmed_urls: list[str] = []
        self.remux_calls: list[str] = []
        self.playing = False
        self.is_fullscreen = False
        self.volume_val = 85

    def set_live_mode(self, active: bool) -> None:
        self._live_mode = bool(active)

    def set_live_channel(self, title: str) -> None:
        self.live_title = title

    def set_live_lines(self, lines: list[tuple[str, str]], active_key: str = "") -> None:
        self.live_lines = list(lines)
        self.active_line_key = active_key

    def play_episode(self, item, route, episode, *, headers=None) -> bool:
        _ = (route, headers)
        self._remux_retried = False
        self.played_urls.append(str(episode.url))
        self.played_titles.append(str(item.title))
        self.playing = True
        self._playback_generation += 1
        self.playback_generation_changed.emit(self._playback_generation)
        return True

    def prewarm_live_channel(self, url: str, headers=None) -> str:
        _ = headers
        self.prewarmed_urls.append(str(url))
        return f"http://127.0.0.1:0/prewarm?u={url}"

    def _on_error(self, _err, err_str: str = "") -> None:
        if not self._remux_retried and self._live_mode:
            self._remux_retried = True
            self.remux_calls.append(str(err_str))
            self.live_remux_started.emit()
            return
        msg = str(err_str or "error")
        self.playback_failed.emit(msg)
        self.live_playback_failed.emit(self._playback_generation, msg)

    def is_playing(self) -> bool:
        return bool(self.playing)

    def toggle_play(self) -> None:
        self.playing = not self.playing

    def pause_if_playing(self) -> None:
        self.playing = False

    def set_volume(self, val: int) -> None:
        self.volume_val = int(val)

    def toggle_mute(self) -> bool:
        self.mute_btn.toggle()
        return bool(self.mute_btn.isChecked())

    def set_fullscreen_state(self, active: bool) -> None:
        self.is_fullscreen = bool(active)

    def toggle_fullscreen(self) -> None:
        self.is_fullscreen = not self.is_fullscreen
        self.fullscreen_toggled.emit(self.is_fullscreen)

    def exit_fullscreen(self) -> None:
        if self.is_fullscreen:
            self.is_fullscreen = False
            self.fullscreen_toggled.emit(False)

    def is_recording(self) -> bool:
        return self._recorder is not None and bool(getattr(self._recorder, "active", False))

    def toggle_recording(self) -> bool:
        return True

    def stop_recording(self) -> str:
        return ""

    def stop_playback(self, *, keep_fullscreen: bool = False) -> None:
        _ = keep_fullscreen
        self.playing = False
        self._playback_generation += 1
        self.playback_generation_changed.emit(self._playback_generation)

    def shutdown(self) -> None:
        self.stop_playback()


def _install_mock_player(page: LiveHubPage) -> _MockD08Player:
    player = _MockD08Player()
    page._player = player
    page.stage.addWidget(player)
    page._connect_player()
    return player


def _make_channel(
    key: str,
    *,
    name: str,
    country: str = "中国大陆",
    category: str = "新闻资讯",
    url: str = "",
    backup_urls: tuple[str, ...] = (),
) -> LiveChannel:
    ch = LiveChannel(
        key=key,
        name=name,
        provider="精选公开源",
        country=country,
        language="中文",
        category=category,
        url=url or f"https://93.184.216.34/{key}.m3u8",
        source_type="hls",
    )
    if backup_urls:
        object.__setattr__(ch, "backup_urls", tuple(backup_urls))
    return ch


# ---------------------------------------------------------------------------
# 1. Static Hygiene: Pure-Native, 0 Hex, 0 Broad Except, <=20 Tooltip, QMenu deleteLater
# ---------------------------------------------------------------------------


def test_d08_static_hygiene_qmenu_delete_later_zero_hex_and_11_timers() -> None:
    hex_pat = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b")
    webengine_pat = re.compile(r"QWebEngine|QtWebEngine|_ensure_browser|open_official")
    targets = (
        "cozone/gui/studio/page_live.py",
        "cozone/gui/studio/live_list_view.py",
    )
    for rel in targets:
        raw = (REPO_ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{rel} has CRLF line endings"
        src = raw.decode("utf-8")
        assert "shiboken6.isValid" in src
        assert not hex_pat.findall(src), f"{rel} contains hardcoded #hex: {hex_pat.findall(src)}"
        assert not webengine_pat.search(src), f"{rel} must preserve 100% pure-native playback"

        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                tname = ast.unparse(node.type) if node.type is not None else "bare"
                assert tname not in {"bare", "Exception", "BaseException"}, f"{rel}:{node.lineno} broad except {tname}"
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                compact = re.sub(r"\s+", "", node.args[0].value)
                assert len(compact) <= 20, f"{rel}:{node.lineno} tooltip > 20 chars: {node.args[0].value!r}"

    # Verify every function instantiating QMenu in page_live.py calls .deleteLater()
    page_src = (REPO_ROOT / "cozone/gui/studio/page_live.py").read_text(encoding="utf-8")
    page_tree = ast.parse(page_src)
    qtimer_ctors = [
        node.lineno
        for node in ast.walk(page_tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "QTimer"
    ]
    assert len(qtimer_ctors) == 11, f"Expected exact 11 QTimer instantiations, got {len(qtimer_ctors)}"

    menu_fns = []
    for node in ast.walk(page_tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            has_qmenu = any(
                isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "QMenu"
                for c in ast.walk(node)
            )
            if has_qmenu:
                has_delete_later = any(
                    isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "deleteLater"
                    for c in ast.walk(node)
                )
                menu_fns.append((node.name, has_delete_later))
    assert len(menu_fns) >= 3
    for fn_name, has_dl in menu_fns:
        assert has_dl, f"Function {fn_name} constructs QMenu without calling deleteLater()"


# ---------------------------------------------------------------------------
# 2. Sub-1.5s Dead-Stream Failover (Bypass Remux on HTTP 4xx/5xx & Timeout;
#    Allow Remux on Codec-Only Errors or When No Untried Backup Remains)
# ---------------------------------------------------------------------------


def test_d08_sub_1500ms_failover_bypasses_remux_on_http_and_timeout_but_keeps_codec_and_last_route(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-failover.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs.json")
    page.resize(1260, 830)
    page.show()
    player = _install_mock_player(page)

    u_main = "https://93.184.216.34/cctv1-main.m3u8"
    u_bak1 = "https://93.184.216.34/cctv1-bak1.m3u8"
    u_bak2 = "https://93.184.216.34/cctv1-bak2.m3u8"
    ch = _make_channel("cctv1", name="CCTV-1 综合", url=u_main, backup_urls=(u_bak1, u_bak2))
    now = time.time()
    store.record_probe("cctv1#bak1", status=LiveHealthStatus.VERIFIED, latency_ms=55, tested_at=now)
    store.record_probe("cctv1#bak2", status=LiveHealthStatus.REACHABLE, latency_ms=190, tested_at=now)

    remux_signals: list[bool] = []
    player.live_remux_started.connect(lambda: remux_signals.append(True))

    try:
        page.set_channels((ch,))
        page.play_channel(ch)
        _flush(qapp)

        # Backup #1 (lowest latency) was proactively prewarmed on play_channel
        assert u_bak1 in player.prewarmed_urls
        assert player.played_urls == [u_main]

        # 1) HTTP 503 on primary while backups exist -> MUST NOT remux; switches immediately in <1.5s!
        t0 = time.perf_counter()
        player._on_error(SimpleNamespace(name="NetworkError"), "HTTP 503 Service Unavailable")
        _flush(qapp)
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.5, f"Failover took {elapsed:.3f}s (>=1.5s)"
        assert player.remux_calls == []
        assert remux_signals == []
        assert player.played_urls == [u_main, u_bak1]

        # 2) Connection timeout on backup 1 while backup 2 exists -> MUST NOT remux; switches immediately!
        t1 = time.perf_counter()
        player._on_error(None, "connection timed out")
        _flush(qapp)
        assert (time.perf_counter() - t1) < 1.5
        assert player.remux_calls == []
        assert player.played_urls == [u_main, u_bak1, u_bak2]

        # 3) On last backup (no untried backup route remaining), HTTP error MAY attempt FFmpeg remux fallback!
        assert page._has_untried_backup_route() is False
        player._on_error(SimpleNamespace(name="NetworkError"), "HTTP 502 Bad Gateway")
        _flush(qapp)
        assert len(player.remux_calls) == 1

        # 4) Codec-only error while backups DO exist -> MUST allow FFmpeg remux fallback!
        ch2 = _make_channel(
            "nhk",
            name="NHK World",
            country="日本",
            url="https://93.184.216.34/nhk-main.m3u8",
            backup_urls=("https://93.184.216.34/nhk-bak.m3u8",),
        )
        page.set_channels((ch2,))
        player.remux_calls.clear()
        page.play_channel(ch2)
        _flush(qapp)
        assert page._has_untried_backup_route() is True
        player._on_error(SimpleNamespace(name="FormatError"), "unsupported codec hvc1")
        _flush(qapp)
        assert len(player.remux_calls) == 1, "Codec-only errors must still be allowed to trigger FFmpeg remux"
    finally:
        page.shutdown()
        page.close()


def test_d08_real_cinema_player_widget_bypasses_ffmpeg_remux_when_live_backup_exists(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify real CinemaPlayerWidget._on_error skips register_remux_stream when LiveHubPage has untried backups."""
    store = LiveHealthStore(tmp_path / "health-real.json")
    page = LiveHubPage(_Host(str(tmp_path)), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-real.json")
    page.resize(1260, 830)
    page.show()
    player = page._ensure_player()
    assert isinstance(player, CinemaPlayerWidget)

    remux_calls: list[str] = []
    stream_calls: list[str] = []

    class _FakeMP:
        def __init__(self) -> None:
            self.playbackStateChanged = _SignalStub()
            self.errorOccurred = _SignalStub()
            self.sources: list[str] = []

        def stop(self) -> None:
            pass

        def setSource(self, qurl) -> None:  # noqa: N802
            self.sources.append(qurl.toString())

        def play(self) -> None:
            pass

        def hasVideo(self) -> bool:  # noqa: N802
            return False

        def position(self) -> int:
            return 0

    fake_mp = _FakeMP()
    monkeypatch.setattr(player, "_ensure_player", lambda: fake_mp)
    monkeypatch.setattr(bridge_mod, "resolve_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(
        player._proxy,
        "register_stream",
        lambda url, **_kw: (stream_calls.append(url), f"http://127.0.0.1:18080/{len(stream_calls)}.m3u8")[1],
    )
    monkeypatch.setattr(
        player._proxy,
        "register_remux_stream",
        lambda url, **_kw: (remux_calls.append(url), f"http://127.0.0.1:18080/remux-{len(remux_calls)}.ts")[1],
    )
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_k: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_k: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_k: None)

    u1 = "https://93.184.216.34/live-real-1.m3u8"
    u2 = "https://93.184.216.34/live-real-2.m3u8"
    ch = _make_channel("real1", name="Real TV", url=u1, backup_urls=(u2,))
    failed_msgs: list[str] = []
    player.playback_failed.connect(failed_msgs.append)

    try:
        page.set_channels((ch,))
        page.play_channel(ch)
        _flush(qapp)
        player._mp = fake_mp
        page._hook_player_media_state()

        t0 = time.perf_counter()
        player._on_error(SimpleNamespace(name="NetworkError"), "HTTP 404 Not Found")
        _flush(qapp)
        dt = time.perf_counter() - t0

        assert dt < 1.5
        assert remux_calls == [], f"FFmpeg remux must NOT preempt when backup route exists: {remux_calls}"
        assert failed_msgs and "404" in failed_msgs[0]
        assert page._current_channel is not None and page._current_channel.url == u2
        assert u2 in stream_calls

        # Now on the last route (no untried backup remains), codec/container error CAN enter remux fallback
        player._mp = fake_mp
        player._sw_decode_retried = True
        player._on_error(SimpleNamespace(name="FormatError"), "unsupported format container demux")
        _flush(qapp)
        assert remux_calls == [u2]
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 3. Native Right-Stage Control Bar (Play/Pause, Volume, Mute + M key, Route Pill, PiP, Fullscreen)
# ---------------------------------------------------------------------------


def test_d08_native_right_stage_control_bar_and_unified_m_key(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-bar.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-bar.json")
    page.resize(1260, 830)
    page.show()
    player = _install_mock_player(page)

    ch = _make_channel(
        "cctv1",
        name="CCTV-1 综合",
        url="https://93.184.216.34/c1-l1.m3u8",
        backup_urls=(
            "https://93.184.216.34/c1-l2.m3u8",
            "https://93.184.216.34/c1-l3.m3u8",
        ),
    )
    pip_hits: list[bool] = []
    fs_hits: list[bool] = []
    page.pip_requested.connect(lambda: pip_hits.append(True))
    page.fullscreen_requested.connect(fs_hits.append)

    try:
        page.set_channels((ch,))
        _flush(qapp)

        # Control bar sits directly below the right-hand video stage
        assert page.stage_ctrl_bar.isVisible()
        assert page.stage_ctrl_bar.geometry().top() >= page.stage.geometry().bottom() - 2
        bar_x = page.stage_ctrl_bar.mapTo(page, QPoint(0, 0)).x()
        dir_right_x = page._directory.mapTo(page, QPoint(page._directory.width(), 0)).x()
        assert bar_x >= dir_right_x - 2

        # Play via right-stage Play button
        page.stage_play_btn.click()
        _flush(qapp)
        assert page._current_channel is not None and page._current_channel.key == "cctv1"
        assert page.stage_play_btn.text() == "暂停"
        assert page.stage_route_btn.text() == "线路 1/3"

        # Pause & Resume via right-stage Play/Pause button
        page.stage_play_btn.click()
        _flush(qapp)
        assert player.playing is False
        assert page.stage_play_btn.text() == "播放"
        page.stage_play_btn.click()
        _flush(qapp)
        assert player.playing is True
        assert page.stage_play_btn.text() == "暂停"

        # Volume slider syncs label & player volume
        page.stage_vol_slider.setValue(42)
        _flush(qapp)
        assert page.stage_vol_lbl.text() == "42%"
        assert player.volume_val == 42

        # Mute button AND unified M key toggle mute in sync
        page.stage_mute_btn.click()
        _flush(qapp)
        assert page._stage_muted is True
        assert page.stage_mute_btn.isChecked() is True
        assert player.mute_btn.isChecked() is True

        m_ev = QKeyEvent(QEvent.KeyPress, Qt.Key_M, Qt.NoModifier)
        page.keyPressEvent(m_ev)
        _flush(qapp)
        assert page._stage_muted is False
        assert page.stage_mute_btn.isChecked() is False
        assert player.mute_btn.isChecked() is False

        # One-click Route Switch Pill cycles 1/3 -> 2/3 -> 3/3 -> 1/3 directly
        page.stage_route_btn.click()
        _flush(qapp)
        assert page.stage_route_btn.text() == "线路 2/3"
        assert player.played_urls[-1] == "https://93.184.216.34/c1-l2.m3u8"

        page.stage_route_btn.click()
        _flush(qapp)
        assert page.stage_route_btn.text() == "线路 3/3"
        assert player.played_urls[-1] == "https://93.184.216.34/c1-l3.m3u8"

        page.stage_route_btn.click()
        _flush(qapp)
        assert page.stage_route_btn.text() == "线路 1/3"
        assert player.played_urls[-1] == "https://93.184.216.34/c1-l1.m3u8"

        # PiP button emits pip_requested
        page.stage_pip_btn.click()
        _flush(qapp)
        assert pip_hits == [True]

        # Fullscreen button toggles fullscreen and hides stage_ctrl_bar in fullscreen
        page.stage_fs_btn.click()
        _flush(qapp)
        assert page._fullscreen is True
        assert fs_hits == [True]
        assert page.stage_ctrl_bar.isVisible() is False

        page.exit_fullscreen()
        _flush(qapp)
        assert page._fullscreen is False
        assert page.stage_ctrl_bar.isVisible() is True
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 4. Top-Level Qt.Tool Fullscreen Overlays, Esc Priority, Auto-Close,
#    180ms Debounced Arrow-Key Prewarm & PageUp / PageDown / Ctrl+Wheel Zapping
# ---------------------------------------------------------------------------


def test_d08_tool_overlays_esc_priority_drawer_autoclose_debounced_prewarm_and_zapping(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-zap.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-zap.json")
    page.resize(1260, 830)
    page.show()
    player = _install_mock_player(page)

    ch1 = _make_channel("c1", name="频道一")
    ch2 = _make_channel("c2", name="频道二")
    ch3 = _make_channel("c3", name="频道三")
    ch4 = _make_channel("c4", name="频道四")

    try:
        # Both _fs_drawer and _keypad_osd are top-level Qt.Tool overlays
        assert bool(page._fs_drawer.windowFlags() & Qt.Tool)
        assert bool(page._fs_drawer.windowFlags() & Qt.FramelessWindowHint)
        assert page._fs_drawer.isWindow()

        assert bool(page._keypad_osd.windowFlags() & Qt.Tool)
        assert bool(page._keypad_osd.windowFlags() & Qt.FramelessWindowHint)
        assert bool(page._keypad_osd.windowFlags() & Qt.WindowTransparentForInput)
        assert page._keypad_osd.isWindow()

        page.set_channels((ch1, ch2, ch3, ch4))
        page.play_channel(ch1)
        _flush(qapp)

        # Enter fullscreen and open _fs_drawer
        page.toggle_fullscreen()
        _flush(qapp)
        assert page._fullscreen is True
        page.show_channel_list()
        _flush(qapp)
        assert page._fs_drawer.isVisible() is True

        # First Esc closes _fs_drawer WITHOUT exiting fullscreen!
        esc1 = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        page.eventFilter(page._fs_drawer, esc1)
        _flush(qapp)
        assert page._fs_drawer.isVisible() is False
        assert page._fullscreen is True

        # Reopen _fs_drawer -> clicking a channel plays it AND automatically closes _fs_drawer!
        page.show_channel_list()
        _flush(qapp)
        assert page._fs_drawer.isVisible() is True
        proxy_item = page._fs_channel_list.item(2)
        assert proxy_item is not None
        page._fs_channel_list.itemClicked.emit(proxy_item)
        _flush(qapp)
        assert page._current_channel is not None and page._current_channel.key == "c3"
        assert page._fs_drawer.isVisible() is False
        assert page._fullscreen is True

        # Second Esc (with drawer already closed) exits fullscreen cleanly
        esc2 = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        page.keyPressEvent(esc2)
        _flush(qapp)
        assert page._fullscreen is False

        # Arrow-key focus in channel_list triggers 180ms debounced prewarm (not immediate storm!)
        player.prewarmed_urls.clear()
        page.channel_list.setCurrentRow(0)
        page.channel_list.setCurrentRow(1)
        page.channel_list.setCurrentRow(3)
        _flush(qapp)
        assert player.prewarmed_urls == [], "Focus prewarm must be 180ms debounced, not immediate"
        assert page._hover_prewarm_timer.interval() == 180
        assert page._hover_prewarm_timer.isActive() is True

        QTest.qWait(240)
        _flush(qapp)
        assert player.prewarmed_urls == [ch4.url], f"Expected only final focused channel prewarmed: {player.prewarmed_urls}"

        # PageDown / PageUp channel zapping
        page.play_channel(ch1)
        _flush(qapp)
        page.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_PageDown, Qt.NoModifier))
        _flush(qapp)
        assert page._current_channel is not None and page._current_channel.key == "c2"

        page.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_PageUp, Qt.NoModifier))
        _flush(qapp)
        assert page._current_channel is not None and page._current_channel.key == "c1"

        # Ctrl+Wheel channel zapping on channel_list and on LiveHubPage
        w_down = QWheelEvent(
            QPointF(20, 20),
            QPointF(20, 20),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.NoButton,
            Qt.ControlModifier,
            Qt.NoScrollPhase,
            False,
        )
        page.channel_list.wheelEvent(w_down)
        _flush(qapp)
        assert page._current_channel is not None and page._current_channel.key == "c2"

        w_up = QWheelEvent(
            QPointF(20, 20),
            QPointF(20, 20),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.NoButton,
            Qt.ControlModifier,
            Qt.NoScrollPhase,
            False,
        )
        page.wheelEvent(w_up)
        _flush(qapp)
        assert page._current_channel is not None and page._current_channel.key == "c1"

        # Normal wheel (no Ctrl) does NOT zap channels
        w_plain = QWheelEvent(
            QPointF(20, 20),
            QPointF(20, 20),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        page.channel_list.wheelEvent(w_plain)
        _flush(qapp)
        assert page._current_channel is not None and page._current_channel.key == "c1"
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 5. Zero Main-Thread Stalls: Async Stop-Recording, Async M3U Drop/Import,
#    and Async 37,702-Channel Search Index with Progressive Fallback
# ---------------------------------------------------------------------------


def test_d08_stop_recording_async_never_blocks_ui_thread_with_and_without_d09_api(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-rec.json")
    page = LiveHubPage(_Host(str(tmp_path)), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-rec.json")
    page.resize(1260, 830)
    page.show()
    player = _install_mock_player(page)

    mp4_a = tmp_path / "live_rec_a.mp4"
    mp4_a.write_bytes(b"ftypmp42" * 512)
    mp4_b = tmp_path / "live_rec_b.mp4"
    mp4_b.write_bytes(b"ftypmp42" * 512)

    class _SlowLegacyRecorder:
        """Simulates pre-D09 LiveMP4Recorder whose synchronous stop() blocks for 300ms."""

        def __init__(self, out_path: Path) -> None:
            self.output_path = out_path
            self.active = True
            self.cancelled = False
            self.returncode = 0
            self.stop_called = False

        def stop(self, *, cancel: bool = False):
            self.cancelled = bool(cancel)
            time.sleep(0.30)
            self.active = False
            self.stop_called = True
            return self.output_path, self.output_path.stat().st_size, 3.0

        def verify_output(self):
            return SimpleNamespace(exists=True, size_bytes=4096, playable=True, intact=True)

    class _D09AsyncRecorder(_SlowLegacyRecorder):
        """Simulates post-D09 LiveMP4Recorder exposing stop_recording_async()."""

        def __init__(self, out_path: Path) -> None:
            super().__init__(out_path)
            self.async_api_used = False

        def stop_recording_async(self, *, cancel: bool = False):
            self.async_api_used = True
            fut: Future = Future()
            res = self.stop(cancel=cancel)
            fut.set_result(res)
            return fut

    try:
        # 1) Pre-D09 recorder: toggle_recording() stop returns in <50ms via FnWorker background wrapper!
        rec_a = _SlowLegacyRecorder(mp4_a)
        player._recorder = rec_a
        t0 = time.perf_counter()
        assert player.toggle_recording() is False
        block_ms = (time.perf_counter() - t0) * 1000.0
        assert block_ms < 50.0, f"stop-recording blocked UI thread for {block_ms:.1f}ms!"
        assert rec_a.stop_called is False  # still running off-thread!

        _wait_until(qapp, lambda: rec_a.stop_called and player._recorder is None, timeout_ms=2500)
        assert "已完成" in page.status_lbl.text()
        assert page.live_rec_open_dir_btn.isVisible()

        # 2) Post-D09 recorder: stop_recording_async() invokes recorder.stop_recording_async() off-thread!
        rec_b = _D09AsyncRecorder(mp4_b)
        player._recorder = rec_b
        done_results: list[tuple[str, str]] = []
        t1 = time.perf_counter()
        assert page.stop_recording_async(on_done=lambda o, p: done_results.append((o, p))) is True
        block_ms_b = (time.perf_counter() - t1) * 1000.0
        assert block_ms_b < 50.0, f"stop_recording_async blocked UI thread for {block_ms_b:.1f}ms!"

        _wait_until(qapp, lambda: len(done_results) == 1, timeout_ms=2500)
        assert rec_b.async_api_used is True
        assert done_results[0][0] == "completed"
        assert Path(done_results[0][1]) == mp4_b
    finally:
        page.shutdown()
        page.close()


def test_d08_local_m3u_drag_drop_and_choose_dialog_use_async_import(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m3u_file = tmp_path / "sample.m3u"
    m3u_file.write_text(
        "#EXTM3U\n"
        "#EXTINF:-1 tvg-country=\"JP\" group-title=\"新闻\",NHK Async Test\n"
        "https://93.184.216.34/nhk-async.m3u8\n",
        encoding="utf-8",
    )

    store = LiveHealthStore(tmp_path / "health-m3u.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-m3u.json")
    page.resize(1260, 830)
    page.show()
    _flush(qapp)

    sync_calls: list[Path] = []
    async_calls: list[Path] = []
    orig_async = page.import_local_file_async

    monkeypatch.setattr(page, "import_local_file", lambda p: (sync_calls.append(Path(p)), 0)[1])

    def _spy_async(p):
        async_calls.append(Path(p))
        return orig_async(p)

    monkeypatch.setattr(page, "import_local_file_async", _spy_async)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_k: (str(m3u_file), ""))

    try:
        # 1) Drag-drop routes to import_local_file_async (NEVER synchronous import_local_file)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(m3u_file))])
        drop_ev = QDropEvent(QPointF(40, 40), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        page.dropEvent(drop_ev)
        assert sync_calls == []
        assert async_calls == [m3u_file]
        _wait_until(qapp, lambda: page.channel_list.count() == 1, timeout_ms=3000)
        assert page._visible_channels[0].name == "NHK Async Test"

        # 2) File picker button (choose_local_playlist) also routes to import_local_file_async
        page.choose_local_playlist()
        assert sync_calls == []
        assert len(async_calls) == 2
        _wait_until(qapp, lambda: not page.is_catalog_loading and page.channel_list.count() == 1, timeout_ms=3000)
    finally:
        page.shutdown()
        page.close()


def test_d08_37702_search_index_builds_asynchronously_with_progressive_fallback(
    qapp: QApplication, tmp_path: Path
) -> None:
    all_37k = (
        get_famelack_channels("tv", "all")
        + get_famelack_channels("radio", "all")
        + get_famelack_channels("webcams", "all")
    )
    assert len(all_37k) == 37_702

    # Force completely cold caches so index must be built from scratch
    with page_live_mod._SEARCH_INDEX_LOCK:
        page_live_mod._SEARCH_INDEX_CACHE.clear()
        page_live_mod._GLOBAL_FAMELACK_INDEX = None
        page_live_mod._GLOBAL_FAMELACK_INDEX_SIG = None
        page_live_mod._GLOBAL_FAMELACK_INDEX_FUTURE = None

    store = LiveHealthStore(tmp_path / "health-idx.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-idx.json")
    page.resize(1260, 830)
    page.show()
    try:
        page._catalog_mode = "tv"
        t0 = time.perf_counter()
        page.set_channels(all_37k)
        set_ms = (time.perf_counter() - t0) * 1000.0
        # Must return quickly without synchronously indexing all 37,702 items on UI thread!
        assert set_ms < 250.0, f"Cold set_channels(37702) stalled main thread for {set_ms:.1f}ms"
        assert page.channel_list.count() == 37_702
        assert page._search_index_warming is True or page._search_index is not None

        # Instant progressive fallback search works immediately even while index is warming!
        page.search_edit.setText("CCTV")
        page._apply_filters()
        assert page.channel_list.count() >= 1
        assert any("CCTV" in c.name.upper() for c in page._visible_channels)

        # Wait for async background ChannelSearchIndex to finish warming
        _wait_until(
            qapp,
            lambda: page._search_index is not None and not page._search_index_warming,
            timeout_ms=8000,
        )
        assert isinstance(page._search_index, ChannelSearchIndex)
        assert len(page._search_index) == 37_702

        # Once warm, pinyin/acronym indexed search completes in <16ms
        page._search_index._last_kw = ""
        t_q = time.perf_counter()
        page.search_edit.setText("bjws")
        page._apply_filters()
        q_ms = (time.perf_counter() - t_q) * 1000.0
        assert q_ms < 16.0, f"Warmed 37k search took {q_ms:.2f}ms"
        assert any("北京卫视" in c.name for c in page._visible_channels)
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 6. Dual-Theme WCAG Contrast & 150%/200% DPI Zero-Clipping with New Control Bar
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", ("obsidian", "alabaster"))
def test_d08_dual_theme_contrast_and_dpi_zero_clipping_with_stage_ctrl_bar(
    qapp: QApplication, tmp_path: Path, theme_name: str
) -> None:
    orig_theme = studio_theme.name
    orig_font = QFont(qapp.font())
    orig_qss = qapp.styleSheet()

    now = time.time()
    epg_svc = LiveEpgService(cache_path=tmp_path / f"epg-{theme_name}.json", logo_dir=tmp_path / f"logos-{theme_name}")
    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="cctv1"><display-name>CCTV-1 综合</display-name></channel>'
        f'<programme start="{_fmt_utc(now - 900)}" stop="{_fmt_utc(now + 900)}" channel="cctv1">'
        "<title>晚间新闻联播</title></programme>"
        f'<programme start="{_fmt_utc(now + 900)}" stop="{_fmt_utc(now + 2700)}" channel="cctv1">'
        "<title>焦点访谈</title></programme>"
        "</tv>"
    ).encode("utf-8")
    epg_svc.ingest_xmltv_bytes(xml_bytes, feed_key="d08", now_ts=now)

    store = LiveHealthStore(tmp_path / f"health-{theme_name}.json")
    channels = (
        _make_channel(
            "cctv1",
            name="CCTV-1 综合",
            country="中国大陆",
            category="综合频道",
            backup_urls=("https://93.184.216.34/cctv1-b2.m3u8", "https://93.184.216.34/cctv1-b3.m3u8"),
        ),
        _make_channel("nhk", name="NHK World", country="日本", category="新闻资讯"),
        _make_channel("bbc", name="BBC News", country="英国", category="新闻资讯"),
    )
    store.record_probe("cctv1", status=LiveHealthStatus.VERIFIED, latency_ms=52, resolution="3840x2160", codec="h265", bitrate=12_000_000, tested_at=now)
    store.record_probe("nhk", status=LiveHealthStatus.VERIFIED, latency_ms=118, resolution="1920x1080", codec="h264", bitrate=5_000_000, tested_at=now)
    store.toggle_favorite("cctv1")

    page = None
    try:
        studio_theme.apply(theme_name, app=qapp)
        _flush(qapp)

        # Verify theme token contrast for right-stage control bar surface and route pill >= 4.5:1
        assert contrast_ratio(studio_theme.color("text"), studio_theme.color("card")) >= 4.5
        assert contrast_ratio(studio_theme.color("text"), studio_theme.color("card2")) >= 4.5
        assert contrast_ratio(studio_theme.color("accent_fg"), studio_theme.color("accent")) >= 4.5

        delegate = LiveChannelDelegate()
        pal = delegate.resolved_palette()
        for bg_key in ("row_bg", "hover_bg", "selected_bg", "active_bg"):
            assert contrast_ratio(pal["title_fg"], pal[bg_key]) >= 4.5

        page = LiveHubPage(
            _Host(),
            health_store=store,
            epg_service=epg_svc,
            auto_probe=False,
            prefs_path=tmp_path / f"prefs-{theme_name}.json",
        )
        player = _install_mock_player(page)
        page.resize(1260, 830)
        page.show()
        page.set_channels(channels, "已加载 3 个精选频道")
        page.play_channel(channels[0])
        player.live_playback_started.emit(player._playback_generation)
        _flush(qapp, ticks=5)

        assert page.stage_ctrl_bar.isVisible()
        assert page.stage_route_btn.text() == "线路 1/3"

        for scale in (1.5, 2.0):
            studio_theme.apply(theme_name, app=qapp)
            qss_scaled = re.sub(
                r"font-size:\s*([0-9.]+)pt",
                lambda m: f"font-size: {float(m.group(1)) * scale:.1f}pt",
                qapp.styleSheet(),
            )
            qapp.setStyleSheet(qss_scaled)
            f_scaled = QFont(qapp.font())
            f_scaled.setPointSizeF(round(9.5 * scale, 2))
            qapp.setFont(f_scaled)
            page.setFont(f_scaled)
            page._refresh_theme_icons()
            page.channel_list.setFont(f_scaled)
            page.channel_list.apply_theme()
            page.resize(1260, 830)
            _flush(qapp, ticks=5)

            clips: list[str] = []
            for cls in (QLabel, QPushButton, QCheckBox):
                for w in page.stage_ctrl_bar.findChildren(cls):
                    if not w.isVisible():
                        continue
                    txt = w.text().strip()
                    if not txt:
                        continue
                    fm = QFontMetrics(w.font())
                    th = fm.height()
                    tw = fm.horizontalAdvance(txt)
                    sh = w.sizeHint()
                    if w.height() < th or w.width() < tw or (isinstance(w, QPushButton) and w.height() < sh.height() - 1):
                        clips.append(
                            f"{cls.__name__}({txt!r}): {w.width()}x{w.height()} < hint {sh.width()}x{sh.height()} / text {tw}x{th}"
                        )
            assert clips == [], f"{theme_name} {int(scale * 100)}% DPI stage_ctrl_bar clipping: {clips}"
    finally:
        if page is not None:
            page.shutdown()
            page.close()
        qapp.setFont(orig_font)
        qapp.setStyleSheet(orig_qss)
        studio_theme.apply(orig_theme, app=qapp)
        epg_svc.shutdown()

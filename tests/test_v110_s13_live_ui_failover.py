"""COZONE Studio v1.1.0 S13 regression suite:
- LiveHubPage 3.5s configurable non-paused stall/error auto-failover (latency-ordered backup rotation + all-failed halt)
- ShimmerSkeleton during initial/large M3U load, < 16ms main-thread tab switch, 0 hardcoded Hex, 0 orphan popups
- Cross-workspace last-watched channel snapshot persistence & recovery
- VirtualChannelListView multi-source ('3源') + measured latency badges, 0px scroll jump during probe updates
- live_ffmpeg_bridge 100% CREATE_NO_WINDOW on Windows + deterministic 'q' trailer flush on stop & exit
- 4-theme x 100%/150%/200% DPI WCAG contrast >= 4.5:1 + S13_live_obsidian.png & S13_live_alabaster.png
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import live_ffmpeg_bridge as bridge
from cozone.core import settings as settings_mod
from cozone.core.live_catalog import GLOBAL_PUBLIC_SOURCES, LiveChannel
from cozone.core.live_epg import LiveEpgService
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore, load_live_prefs
from cozone.core.live_probe import LiveProbeResult
from cozone.gui.studio import page_live as page_live_mod
from cozone.gui.studio.live_list_view import (
    LiveChannelDelegate,
    VirtualChannelListView,
    VirtualChannelRow,
    contrast_ratio,
)
from cozone.gui.studio.motion import ShimmerSkeleton
from cozone.gui.studio.page_live import DEFAULT_FAILOVER_TIMEOUT_SEC, LiveHubPage
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.qt_helpers import qapp as _shared_qapp

REPO_ROOT = Path(__file__).resolve().parents[1]
SCREEN_DIR = Path(r"D:\cozone-build\verify-110\screens")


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


class _Host:
    def __init__(self, out_dir: str = "") -> None:
        self.s = SimpleNamespace(proxy_for=lambda _name: "", out_dir=out_dir)

    def analyse_text(self, text: str) -> dict:
        return {"count": 0, "text": text}


class _SignalStub:
    def __init__(self) -> None:
        self._slots: list = []

    def connect(self, slot) -> None:
        self._slots.append(slot)

    def emit(self, *args) -> None:
        for slot in list(self._slots):
            slot(*args)


class _MockFailoverPlayer(QWidget):
    """Controllable live player mock supporting startup hang, backend errors, position advance, and mid-stream stall."""

    def __init__(self) -> None:
        super().__init__()
        self.playback_generation_changed = _SignalStub()
        self.live_playback_started = _SignalStub()
        self.live_playback_failed = _SignalStub()
        self.live_media_info_changed = _SignalStub()
        self.fullscreen_toggled = _SignalStub()
        self.previous_channel_requested = _SignalStub()
        self.next_channel_requested = _SignalStub()
        self.channel_list_requested = _SignalStub()
        self.fullscreen_drawer_requested = _SignalStub()
        self.status_message = _SignalStub()
        self.live_line_selected = _SignalStub()
        self.played_urls: list[str] = []
        self.played_titles: list[str] = []
        self.live_lines: list[tuple[str, str]] = []
        self.active_line_key: str = ""
        self.playing: bool = False
        self.stalled: bool = False
        self.pos_ms: int = 0
        self.generation: int = 0
        self.stop_calls: int = 0
        self.shutdown_calls: int = 0
        self.is_fullscreen: bool = False

    def set_live_mode(self, active: bool) -> None:
        self.live_mode = bool(active)

    def set_live_channel(self, title: str) -> None:
        self.live_title = title

    def set_live_lines(self, lines: list[tuple[str, str]], active_key: str = "") -> None:
        self.live_lines = list(lines)
        self.active_line_key = active_key

    def play_episode(self, item, route, episode, *, headers=None) -> bool:
        _ = (route, headers)
        self.played_urls.append(str(episode.url))
        self.played_titles.append(str(item.title))
        self.playing = True
        self.stalled = False
        self.pos_ms = 0
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)
        return True

    def current_position_ms(self) -> int:
        return int(self.pos_ms)

    def is_playing(self) -> bool:
        return bool(self.playing)

    def pause_if_playing(self) -> None:
        self.playing = False

    def toggle_play(self) -> None:
        self.playing = not self.playing

    def stop_playback(self, *, keep_fullscreen: bool = False) -> None:
        _ = keep_fullscreen
        self.stop_calls += 1
        self.playing = False
        self.stalled = False
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.stop_playback()


class _LiveChannelWithLines(LiveChannel):
    """Subclass preserving __dict__ for testing legacy dynamic `.lines` attributes on slotted LiveChannel."""


def _make_channel(
    key: str = "cctv1",
    *,
    name: str = "CCTV-1 综合",
    country: str = "中国大陆",
    category: str = "综合频道",
    url: str = "https://93.184.216.34/cctv1-primary.m3u8",
    backup_urls: tuple[str, ...] = (),
    lines: tuple | list = (),
) -> LiveChannel:
    cls = _LiveChannelWithLines if lines else LiveChannel
    ch = cls(
        key=key,
        name=name,
        provider="精选公开源",
        country=country,
        language="中文",
        category=category,
        url=url,
        source_type="hls",
        backup_urls=tuple(backup_urls),
    )
    if lines:
        object.__setattr__(ch, "lines", tuple(lines))
    return ch


def _install_mock_player(page: LiveHubPage) -> _MockFailoverPlayer:
    player = _MockFailoverPlayer()
    page._player = player
    page.stage.addWidget(player)
    page._connect_player()
    return player


# ---------------------------------------------------------------------------
# 1. Static Hygiene: Zero Hardcoded Hex, ShimmerSkeleton load_ui, UTF-8 LF
# ---------------------------------------------------------------------------


def test_s13_zero_hardcoded_hex_shimmer_skeleton_and_utf8_lf(qapp: QApplication, tmp_path: Path) -> None:
    hex_pat = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b")
    for rel in (
        "cozone/gui/studio/page_live.py",
        "cozone/gui/studio/live_list_view.py",
        "cozone/core/live_ffmpeg_bridge.py",
        "tests/test_v110_s13_live_ui_failover.py",
    ):
        fp = REPO_ROOT / rel
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} must not contain UTF-8 BOM"
        assert b"\r\n" not in raw, f"{rel} must use pure LF line endings (0 CRLF)"
        if rel.startswith("cozone/gui/"):
            text = raw.decode("utf-8")
            hits = hex_pat.findall(text)
            assert not hits, f"{rel} contains residual hardcoded Hex colors: {hits}"

    store = LiveHealthStore(tmp_path / "health.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs.json")
    try:
        assert page.failover_timeout_sec == pytest.approx(DEFAULT_FAILOVER_TIMEOUT_SEC) == pytest.approx(3.5)
        assert isinstance(page.channel_skeleton, ShimmerSkeleton)
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 2. 3.5s Auto-Failover: Latency Ordering, Timeout/Error Rotation, Pause Guard & Exhaustion Stop
# ---------------------------------------------------------------------------


def test_s13_auto_failover_latency_priority_timeout_error_and_all_failed_halt(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LiveHealthStore(tmp_path / "health.json")
    prefs_fp = tmp_path / "prefs.json"
    page = LiveHubPage(
        _Host(),
        health_store=store,
        auto_probe=False,
        failover_timeout_sec=0.11,
        prefs_path=prefs_fp,
    )
    page.resize(1180, 760)
    page.show()
    _flush(qapp)
    player = _install_mock_player(page)

    u_primary = "https://93.184.216.34/cctv1-main.m3u8"
    u_slow = "https://93.184.216.34/cctv1-bak-slow.m3u8"
    u_fast = "https://93.184.216.34/cctv1-bak-fast.m3u8"
    u_mid = "https://93.184.216.34/cctv1-bak-mid.m3u8"
    ch = _make_channel(
        "cctv1",
        url=u_primary,
        backup_urls=(u_slow, u_fast, u_mid),
    )

    now = time.time()
    # Pre-seed measured latencies for the 3 synthesized backup keys: #bak1=640ms, #bak2=70ms, #bak3=230ms
    store.record_probe("cctv1#bak1", status=LiveHealthStatus.REACHABLE, latency_ms=640, tested_at=now)
    store.record_probe("cctv1#bak2", status=LiveHealthStatus.VERIFIED, latency_ms=70, tested_at=now)
    store.record_probe("cctv1#bak3", status=LiveHealthStatus.REACHABLE, latency_ms=230, tested_at=now)

    probed_calls: list[bool] = []
    monkeypatch.setattr(page, "reprobe_channels", lambda: probed_calls.append(True))

    try:
        page.set_channels((ch,))
        row0 = page.channel_list.channel_model.row_at(0)
        assert row0 is not None and row0.line_count == 4

        # Start primary stream and simulate startup hang (no live_playback_started within 0.11s)
        page.play_channel(ch)
        assert player.played_urls == [u_primary]

        # Must auto-switch to lowest-latency backup u_fast (70ms) FIRST with 1/3 banner
        _wait_until(qapp, lambda: len(player.played_urls) == 2, timeout_ms=1500)
        assert player.played_urls[-1] == u_fast
        assert page.failover_banner.isVisible()
        assert page.failover_banner_lbl.text() == "主源连接超时，已自动切换至备用源 1/3"
        assert "主源连接超时，已自动切换至备用源 1/3" in page.status_lbl.text()
        assert not page.failover_reprobe_btn.isVisible()

        # Backup 1 (u_fast) hits immediate media backend error -> rotates to next lowest-latency u_mid (230ms) (2/3)
        player.live_playback_failed.emit(player.generation, "HTTP 502 Bad Gateway")
        _flush(qapp)
        assert len(player.played_urls) == 3
        assert player.played_urls[-1] == u_mid
        assert "已自动切换至备用源 2/3" in page.failover_banner_lbl.text()

        # Backup 2 (u_mid) starts playing normally, advances position, then user pauses: must NOT failover while paused!
        player.live_playback_started.emit(player.generation)
        player.pos_ms = 1800
        _flush(qapp)
        page.pause_if_playing()
        QTest.qWait(240)
        _flush(qapp)
        assert len(player.played_urls) == 3, "Paused stream must never trigger stall auto-failover"

        # Resume playback on u_mid, then freeze position mid-stream -> after 0.11s rotates to u_slow (640ms) (3/3)
        page._is_paused = False
        player.playing = True
        page._arm_failover_watchdog()
        player.live_playback_started.emit(player.generation)
        player.pos_ms = 3200
        page._on_failover_watchdog_tick()  # records pos_ms = 3200
        _wait_until(qapp, lambda: len(player.played_urls) == 4, timeout_ms=1500)
        assert player.played_urls[-1] == u_slow
        assert page.failover_banner_lbl.text() == "主源连接超时，已自动切换至备用源 3/3"

        # Backup 3 (u_slow) also fails -> ALL 3/3 backups exhausted: stop deterministically + show reprobe CTA!
        player.live_playback_failed.emit(player.generation, "404 Not Found")
        _flush(qapp)
        assert len(player.played_urls) == 4
        assert page._station_all_failed is True
        assert not page._failover_watchdog.isActive()
        assert page.failover_banner.isVisible()
        assert page.failover_reprobe_btn.isVisible()
        assert page.failover_reprobe_btn.isEnabled()

        # Verify ZERO infinite retry loop over an additional 260ms wait
        QTest.qWait(260)
        _flush(qapp)
        assert len(player.played_urls) == 4

        # Clicking the reprobe button resets cooldown and triggers reprobe
        page.failover_reprobe_btn.click()
        _flush(qapp)
        assert probed_calls == [True]
        assert not page.failover_banner.isVisible()
    finally:
        page.shutdown()
        page.close()


def test_s13_lines_attribute_failover_and_last_watched_snapshot_recovery(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health.json")
    prefs_fp = tmp_path / "prefs.json"
    page = LiveHubPage(
        _Host(),
        health_store=store,
        auto_probe=False,
        failover_timeout_sec=0.12,
        prefs_path=prefs_fp,
    )
    page.resize(1120, 720)
    page.show()
    _flush(qapp)
    player = _install_mock_player(page)

    ch_nhk = _make_channel(
        "nhk-world",
        name="NHK World",
        country="日本",
        category="新闻资讯",
        url="https://93.184.216.34/nhk-l1.m3u8",
        lines=(
            {"key": "nhk-l2", "url": "https://93.184.216.34/nhk-l2.m3u8", "latency_ms": 190},
            {"key": "nhk-l3", "url": "https://93.184.216.34/nhk-l3.m3u8", "latency_ms": 55},
        ),
    )
    try:
        page.set_channels((ch_nhk,))
        page.play_channel(ch_nhk)
        # Primary fails -> jumps to nhk-l3 (55ms < 190ms)
        player.live_playback_failed.emit(player.generation, "connection timeout 超时")
        _flush(qapp)
        assert player.played_urls == [
            "https://93.184.216.34/nhk-l1.m3u8",
            "https://93.184.216.34/nhk-l3.m3u8",
        ]
        assert page.failover_banner_lbl.text() == "主源连接超时，已自动切换至备用源 1/2"

        # Confirm playback on backup line -> records last_watched_channel_snapshot
        player.live_playback_started.emit(player.generation)
        _flush(qapp)
        snap = page.last_watched_channel_snapshot()
        assert snap is not None
        assert snap["key"] == "nhk-world"
        assert snap["name"] == "NHK World"
        disk_prefs = load_live_prefs(prefs_fp)
        assert disk_prefs["last_watched_channel"]["name"] == "NHK World"
    finally:
        page.shutdown()
        page.close()

    # Fresh LiveHubPage instance (simulating cross-workspace / app session recovery) restores snapshot
    page2 = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=prefs_fp)
    page2.resize(1120, 720)
    page2.show()
    _flush(qapp)
    player2 = _install_mock_player(page2)
    try:
        page2.set_channels((ch_nhk,))
        assert page2.resume_last_btn.isVisible()
        restored = page2.restore_last_watched_channel(auto_play=True)
        assert restored is not None and restored.name == "NHK World"
        assert len(player2.played_urls) == 1
    finally:
        page2.shutdown()
        page2.close()


# ---------------------------------------------------------------------------
# 3. ShimmerSkeleton First-Load, < 16ms Main-Thread Tab Switch & 0 Orphan Popups
# ---------------------------------------------------------------------------


def test_s13_shimmer_skeleton_under_16ms_switch_and_zero_orphan_popups(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.page_cinema.fetch_playable_catalog_page", lambda *_a, **_k: ([], [], 0))
    monkeypatch.setattr(page_live_mod, "probe_channels", lambda *_a, **_k: ())

    from cozone.gui.studio.window import StudioWindow

    pre_existing_top = set(QApplication.topLevelWidgets())
    opts = settings_mod.Settings(out_dir=str(tmp_path / "dl"))
    opts.check_updates = False
    win = StudioWindow(opts, start_in_tray=False, resume_restored=False)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    try:
        win.resize(1280, 820)
        win.show()
        _flush(qapp)

        # Warm first creation + switch or pre-hydrated switch measurement:
        # Measure synchronous main-thread cost of switching into Live workspace
        t0 = time.perf_counter()
        win.switch_workspace("live")
        cold_switch_ms = (time.perf_counter() - t0) * 1000.0

        page = win.page_live
        assert page is not None
        # Right on initial entry before deferred seed timer fires, ShimmerSkeleton is displayed!
        assert page.is_catalog_loading is True
        assert page.channel_list_stack.currentWidget() is page.channel_skeleton

        # Wait for deferred seed load to populate channels
        _wait_until(qapp, lambda: not page.is_catalog_loading and page.channel_list.count() > 0, timeout_ms=2000)
        assert page.channel_list_stack.currentWidget() is page.channel_list

        # Measure synchronous main-thread tab switch into Live workspace (cinema -> live)
        win.switch_workspace("cinema")
        _flush(qapp)
        t1 = time.perf_counter()
        win.switch_workspace("live")
        warm_switch_ms = (time.perf_counter() - t1) * 1000.0
        assert warm_switch_ms < 16.0, f"Switching to Live workspace took {warm_switch_ms:.2f}ms (>= 16ms)"
        assert cold_switch_ms < 120.0

        # Simulate importing a large 600-channel M3U asynchronously: ShimmerSkeleton MUST show while loading
        gate = SimpleNamespace(allow=False)
        large_pool = tuple(
            _make_channel(f"m3u-{i:04d}", name=f"国际测试频道 {i:04d}", url=f"https://93.184.216.34/s{i}.m3u8")
            for i in range(600)
        )

        def _slow_load_m3u(*_args, **_kwargs):
            deadline = time.monotonic() + 1.5
            while not gate.allow and time.monotonic() < deadline:
                time.sleep(0.01)
            return large_pool

        monkeypatch.setattr(page_live_mod, "load_m3u", _slow_load_m3u)
        page.load_source(GLOBAL_PUBLIC_SOURCES[0])
        qapp.processEvents()
        assert page.is_catalog_loading is True
        assert page.channel_list_stack.currentWidget() is page.channel_skeleton
        assert page.channel_skeleton.isVisible()

        gate.allow = True
        _wait_until(qapp, lambda: page.channel_list.count() == 600, timeout_ms=3000)
        assert page.is_catalog_loading is False
        assert page.channel_list_stack.currentWidget() is page.channel_list

        # Open transient overlays + add/remove custom source dynamic cards, then switch pages -> 0 orphan popups
        page.custom_source_store.add_source("测试订阅A", "https://93.184.216.34/a.m3u")
        page._ensure_directory_cards_built()
        page._refresh_custom_sources_ui()
        for src_item in list(page.custom_source_store.list_sources()):
            page._remove_custom_source(src_item.key)

        page._keypad_osd.setText("008")
        page._keypad_osd.show()
        page._show_failover_banner("主源连接超时，已自动切换至备用源 1/2", all_failed=False)
        _flush(qapp)

        win.switch_workspace("cinema")
        _flush(qapp)

        orphans = [
            w for w in QApplication.topLevelWidgets()
            if w is not win and w not in pre_existing_top and w.isVisible()
        ]
        assert orphans == [], f"Found visible orphan top-level popups after leaving Live page: {orphans}"
    finally:
        win.quit_app(force=True)
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. Speed-Probe Scroll Stability (0px Jump) + Multi-Source ('3源') & Latency Badges
# ---------------------------------------------------------------------------


def test_s13_probe_updates_preserve_exact_scroll_and_render_multisource_badges(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs.json")
    page.resize(1160, 760)
    page.show()
    _flush(qapp)

    try:
        channels: list[LiveChannel] = []
        # Station 0 has 3 lines ('3源'), followed by 140 distinct channels
        for line_i in range(1, 4):
            channels.append(
                _make_channel(
                    f"multi-cctv-{line_i}",
                    name=f"东方卫视 线路{line_i}",
                    url=f"https://93.184.216.34/dfws-{line_i}.m3u8",
                )
            )
        for idx in range(140):
            channels.append(
                _make_channel(
                    f"ch-{idx:03d}",
                    name=f"卫视测试频道 {idx:03d}",
                    url=f"https://93.184.216.34/ch-{idx:03d}.m3u8",
                )
            )
        page.set_channels(channels)
        _flush(qapp)

        delegate = page.channel_list._delegate
        row_multi = page.channel_list.channel_model.row_at(0)
        assert row_multi is not None and row_multi.line_count == 3
        src_badge = delegate.source_badge_spec(row_multi)
        assert src_badge is not None and src_badge[0] == "3源"

        vbar = page.channel_list.verticalScrollBar()
        assert vbar.maximum() > 800
        locked_scroll_px = min(vbar.maximum(), 1537)
        vbar.setValue(locked_scroll_px)
        _flush(qapp)
        assert vbar.value() == locked_scroll_px

        now = time.time()
        for round_idx in range(8):
            batch = [
                LiveProbeResult(
                    key=channels[round_idx * 5 + k].key,
                    status=LiveHealthStatus.VERIFIED if k % 2 == 0 else LiveHealthStatus.REACHABLE,
                    latency_ms=65 + (k * 220),
                    checked_at=now + round_idx,
                    resolution="1920x1080",
                )
                for k in range(5)
            ]
            with page._probe_pending_lock:
                page._probe_pending.extend(batch)
            page._flush_probe_results()
            _flush(qapp)
            assert vbar.value() == locked_scroll_px, (
                f"Scrollbar jumped during probe batch {round_idx}: {vbar.value()} != {locked_scroll_px}"
            )

        probed_row = page.channel_list.channel_model.row_at(0)
        assert probed_row is not None and probed_row.latency_ms == 65 and probed_row.tested_at > 0
        lat_badge = delegate.latency_badge_spec(probed_row)
        assert lat_badge is not None and lat_badge[0] == "65ms" and lat_badge[1] == "fast"
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 5. live_ffmpeg_bridge: Windows CREATE_NO_WINDOW & Deterministic 'q' Trailer Flush
# ---------------------------------------------------------------------------


def test_s13_ffmpeg_bridge_create_no_window_and_deterministic_q_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        assert bridge.ffmpeg_creationflags() & bridge.WIN_CREATE_NO_WINDOW == bridge.WIN_CREATE_NO_WINDOW
        # Even if subprocess.CREATE_NO_WINDOW is missing, Windows fallback still enforces 0x08000000
        monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
        assert bridge.ffmpeg_creationflags() == bridge.WIN_CREATE_NO_WINDOW
        monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", bridge.WIN_CREATE_NO_WINDOW, raising=False)

    # 1. Deterministic mock audit: verify creationflags & 'q\n' write + handle closure on stop AND cleanup
    spawned: list[SimpleNamespace] = []

    class _FakeStdin:
        def __init__(self, owner) -> None:
            self._owner = owner
            self.buf = b""
            self.flushed = False
            self.closed = False

        def write(self, data: bytes) -> int:
            self.buf += bytes(data)
            if b"q" in self.buf:
                self._owner.returncode = 0
            return len(data)

        def flush(self) -> None:
            self.flushed = True

        def close(self) -> None:
            self.closed = True

    class _FakePipe:
        def __init__(self) -> None:
            self.closed = False

        def read(self, _n: int = -1) -> bytes:
            return b""

        def close(self) -> None:
            self.closed = True

    class _FakePopen:
        def __init__(self, cmd, **kwargs) -> None:
            self.cmd = list(cmd)
            self.kwargs = dict(kwargs)
            self.returncode: int | None = None
            self.killed = False
            self.stdin = _FakeStdin(self) if kwargs.get("stdin") == subprocess.PIPE else None
            self.stdout = _FakePipe() if kwargs.get("stdout") == subprocess.PIPE else None
            self.stderr = None
            spawned.append(self)

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            if self.returncode is None:
                raise subprocess.TimeoutExpired(self.cmd, timeout or 0.1)
            return self.returncode

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

    monkeypatch.setattr(bridge.subprocess, "Popen", _FakePopen)

    remux = bridge.LiveFFmpegRemuxSession(
        "https://93.184.216.34/live.m3u8",
        public_only=False,
        ffmpeg_exe="ffmpeg-mock",
    )
    assert spawned[-1].kwargs.get("creationflags", 0) & bridge.WIN_CREATE_NO_WINDOW == bridge.WIN_CREATE_NO_WINDOW
    remux.close()
    assert spawned[-1].stdout.closed is True

    # Corrupt stub file (< valid moov/mdat) must be cleaned up automatically on stop
    corrupt_mp4 = tmp_path / "corrupt_stub.mp4"
    corrupt_mp4.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 2048)
    rec1 = bridge.LiveMP4Recorder((tmp_path / "src.ts").as_uri(), corrupt_mp4, ffmpeg_exe="ffmpeg-mock")
    rec1.start()
    proc1 = spawned[-1]
    assert proc1.kwargs.get("creationflags", 0) & bridge.WIN_CREATE_NO_WINDOW == bridge.WIN_CREATE_NO_WINDOW
    _, sz1, _ = rec1.stop()
    assert proc1.stdin.buf.startswith(b"q\n") and proc1.stdin.flushed and proc1.stdin.closed
    assert proc1.killed is False
    assert sz1 == 0 and not corrupt_mp4.exists(), "Corrupt trailer-less stub file must be removed"

    # Active recorder during app exit: cleanup_all_ffmpeg_processes() MUST send 'q\n' before reaping
    exit_mp4 = tmp_path / "exit_stub.mp4"
    rec2 = bridge.LiveMP4Recorder((tmp_path / "src2.ts").as_uri(), exit_mp4, ffmpeg_exe="ffmpeg-mock")
    rec2.start()
    proc2 = spawned[-1]
    bridge.cleanup_all_ffmpeg_processes(grace_timeout=0.5)
    assert proc2.stdin.buf.startswith(b"q\n") and proc2.stdin.flushed and proc2.stdin.closed
    assert len(bridge._ACTIVE_PROCS) == 0 and len(bridge._ACTIVE_RECORDERS) == 0

    # 2. Real FFmpeg binary E2E verification: record real live stream & verify playable indexed MP4 on exit flush
    monkeypatch.undo()
    exe = bridge.resolve_ffmpeg_exe()
    if exe:
        src_ts = tmp_path / "fixture_live.ts"
        gen_cmd = [
            exe,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100",
            "-t",
            "3.0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            str(src_ts),
        ]
        gen_res = subprocess.run(gen_cmd, capture_output=True, timeout=20, creationflags=bridge.ffmpeg_creationflags())
        assert gen_res.returncode == 0 and src_ts.is_file()

        real_out = tmp_path / "recorded_live.mp4"
        real_rec = bridge.LiveMP4Recorder(src_ts.as_uri(), real_out, ffmpeg_exe=exe)
        real_rec.start()
        assert real_rec.creationflags_used & bridge.WIN_CREATE_NO_WINDOW == bridge.WIN_CREATE_NO_WINDOW
        real_rec.wait_finished(timeout=10.0)
        probe = bridge.probe_mp4_media(real_out, ffmpeg_exe=exe)
        assert probe.ok is True, f"Recorded MP4 failed integrity probe: {probe}"
        assert probe.has_video and probe.duration_us > 0

        # Live continuous HTTP stream stopped mid-stream via cleanup_all_ffmpeg_processes() ('q' trailer flush)
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        ts_bytes = src_ts.read_bytes()
        stop_srv = threading.Event()

        class _LiveDripHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.end_headers()
                chunk = 188 * 64
                try:
                    while not stop_srv.is_set():
                        for off in range(0, len(ts_bytes), chunk):
                            if stop_srv.is_set():
                                return
                            self.wfile.write(ts_bytes[off : off + chunk])
                            self.wfile.flush()
                            stop_srv.wait(0.015)
                except OSError:
                    return

            def log_message(self, fmt: str, *args) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _LiveDripHandler)
        srv.daemon_threads = True
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            live_url = f"http://127.0.0.1:{srv.server_address[1]}/stream/live.ts"
            exit_live_mp4 = tmp_path / "exit_flushed_live.mp4"
            live_rec = bridge.LiveMP4Recorder(live_url, exit_live_mp4, ffmpeg_exe=exe)
            live_rec.start()
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if exit_live_mp4.is_file() and exit_live_mp4.stat().st_size > 16384:
                    break
                time.sleep(0.05)
            assert live_rec.active is True
            # Trigger software-exit cleanup while live stream is still actively transmitting
            bridge.cleanup_all_ffmpeg_processes(grace_timeout=2.5)
            assert live_rec.active is False
            assert live_rec.flushed_cleanly is True
            assert len(bridge._ACTIVE_PROCS) == 0 and len(bridge._ACTIVE_RECORDERS) == 0
            exit_probe = bridge.probe_mp4_media(exit_live_mp4, ffmpeg_exe=exe)
            assert exit_probe.ok is True, f"Mid-stream exit-flushed MP4 failed probe: {exit_probe}"

            # Also verify TS container stop flush & 188-byte packet alignment
            live_ts_out = tmp_path / "stopped_live.ts"
            ts_rec = bridge.LiveMP4Recorder(live_url, live_ts_out, ffmpeg_exe=exe)
            ts_rec.start()
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if live_ts_out.is_file() and live_ts_out.stat().st_size > 16384:
                    break
                time.sleep(0.05)
            _, ts_sz, _ = ts_rec.stop()
            assert ts_rec.flushed_cleanly is True
            assert ts_sz >= 188 * 10 and ts_sz % 188 == 0
            assert live_ts_out.read_bytes()[0] == 0x47
        finally:
            stop_srv.set()
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 6. 4-Theme x HiDPI WCAG Contrast >= 4.5:1 & Obsidian / Alabaster Screenshots
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
@pytest.mark.parametrize("scale_pct", (100, 150, 200))
def test_s13_four_themes_hidpi_wcag_contrast_and_metrics(
    qapp: QApplication, theme_name: str, scale_pct: int
) -> None:
    orig_theme = studio_theme.name
    try:
        studio_theme.apply(theme_name, app=qapp)
        qapp.processEvents()

        delegate = LiveChannelDelegate()
        font = QFont(qapp.font())
        font.setPointSizeF(round(9.5 * scale_pct / 100.0, 2))
        metrics = delegate.compute_metrics(font)
        pal = delegate.resolved_palette()

        badge_fm = QFontMetrics(metrics.badge_font)
        assert metrics.badge_height >= badge_fm.boundingRect("未测速1450ms3源4K").height() + 2 * metrics.badge_pad_y

        for bg_key in ("row_bg", "hover_bg", "selected_bg", "active_bg"):
            bg = pal[bg_key]
            for fg_key in ("title_fg", "dead_title_fg", "epg_fg", "epg_empty_fg", "num_fg", "accent_fg"):
                ratio = contrast_ratio(pal[fg_key], bg)
                assert ratio >= 4.5, f"{theme_name}@{scale_pct}% {fg_key} on {bg_key} contrast {ratio:.2f} < 4.5"

        assert contrast_ratio(pal["badge_sources_fg"], pal["badge_sources_bg"]) >= 4.5
        assert contrast_ratio(pal["badge_4k_fg"], pal["badge_4k_bg"]) >= 4.5
        assert contrast_ratio(pal["monogram_fg"], pal["card2_bg"]) >= 4.5

        now = time.time()
        for lat, tested in ((68, now), (480, now), (1320, now), (0, 0.0)):
            row = VirtualChannelRow(
                channel=_make_channel("c-wcag"),
                status_key="unknown" if tested == 0.0 else "verified",
                status_label="未检测" if tested == 0.0 else "可用",
                resolution="4K",
                is_favorite=True,
                is_active=False,
                tooltip="",
                line_count=3,
                latency_ms=lat,
                tested_at=tested,
            )
            lat_spec = delegate.latency_badge_spec(row, pal)
            src_spec = delegate.source_badge_spec(row, pal)
            assert lat_spec is not None and contrast_ratio(lat_spec[2], lat_spec[3]) >= 4.5
            assert src_spec is not None and src_spec[0] == "3源" and contrast_ratio(src_spec[1], src_spec[2]) >= 4.5

        # Failover banner & OSD token contrast >= 4.5:1
        fg_text = QColor(studio_theme.token("text"))
        for bg_tok in ("card2", "err_bg", "surface", "surface3"):
            assert contrast_ratio(fg_text, QColor(studio_theme.token(bg_tok))) >= 4.5
    finally:
        studio_theme.apply(orig_theme, app=qapp)


def test_s13_render_obsidian_and_alabaster_live_screenshots(qapp: QApplication, tmp_path: Path) -> None:
    SCREEN_DIR.mkdir(parents=True, exist_ok=True)
    orig_theme = studio_theme.name
    now = time.time()

    def _fmt_utc(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")

    epg_svc = LiveEpgService(cache_path=tmp_path / "epg.json", logo_dir=tmp_path / "logos")
    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="cctv1"><display-name>CCTV-1 综合</display-name></channel>'
        '<channel id="nhk"><display-name>NHK World</display-name></channel>'
        f'<programme start="{_fmt_utc(now - 900)}" stop="{_fmt_utc(now + 1800)}" channel="cctv1">'
        "<title>晚间新闻联播</title></programme>"
        f'<programme start="{_fmt_utc(now + 1800)}" stop="{_fmt_utc(now + 3600)}" channel="cctv1">'
        "<title>焦点访谈</title></programme>"
        f'<programme start="{_fmt_utc(now - 600)}" stop="{_fmt_utc(now + 1200)}" channel="nhk">'
        "<title>NHK Newsline</title></programme>"
        "</tv>"
    ).encode("utf-8")
    epg_svc.ingest_xmltv_bytes(xml_bytes, feed_key="s13", now_ts=now)

    store = LiveHealthStore(tmp_path / "health-shot.json")
    channels = (
        _make_channel(
            "cctv1",
            name="CCTV-1 综合",
            country="中国大陆",
            category="新闻资讯",
            url="https://93.184.216.34/cctv1-1.m3u8",
            backup_urls=(
                "https://93.184.216.34/cctv1-2.m3u8",
                "https://93.184.216.34/cctv1-3.m3u8",
            ),
        ),
        _make_channel(
            "nhk",
            name="NHK World",
            country="日本",
            category="新闻资讯",
            url="https://93.184.216.34/nhk-1.m3u8",
            backup_urls=("https://93.184.216.34/nhk-2.m3u8",),
        ),
        _make_channel(
            "tvbs",
            name="TVBS 新闻台",
            country="台湾",
            category="新闻资讯",
            url="https://93.184.216.34/tvbs.m3u8",
        ),
        _make_channel(
            "bbc",
            name="BBC News HD",
            country="英国",
            category="新闻资讯",
            url="https://93.184.216.34/bbc.m3u8",
        ),
        _make_channel(
            "doc4k",
            name="纪实人文 4K",
            country="中国大陆",
            category="纪录科教",
            url="https://93.184.216.34/doc4k.m3u8",
        ),
    )
    store.record_probe("cctv1", status=LiveHealthStatus.VERIFIED, latency_ms=68, resolution="3840x2160", tested_at=now)
    store.record_probe("nhk", status=LiveHealthStatus.VERIFIED, latency_ms=142, resolution="1920x1080", tested_at=now)
    store.record_probe("tvbs", status=LiveHealthStatus.REACHABLE, latency_ms=520, resolution="1920x1080", tested_at=now)
    store.record_probe("bbc", status=LiveHealthStatus.REACHABLE, latency_ms=1180, resolution="1280x720", tested_at=now)
    store.toggle_favorite("cctv1")

    page = LiveHubPage(
        _Host(),
        health_store=store,
        epg_service=epg_svc,
        auto_probe=False,
        prefs_path=tmp_path / "prefs-shot.json",
    )
    try:
        page.resize(1280, 800)
        page.show()
        page.set_channels(channels, "已加载 5 个频道")
        page._show_failover_banner("主源连接超时，已自动切换至备用源 1/2", all_failed=False)
        page._failover_banner_timer.stop()

        for theme_name, out_name in (
            ("obsidian", "S13_live_obsidian.png"),
            ("alabaster", "S13_live_alabaster.png"),
        ):
            studio_theme.apply(theme_name, app=qapp)
            page.channel_list.apply_theme()
            page._refresh_theme_icons()
            _flush(qapp, ticks=6)
            pix = page.grab()
            img = pix.toImage()
            assert img.width() == 1280 and img.height() == 800
            sampled_colors = {
                img.pixelColor(x, y).name()
                for x in range(20, img.width(), 60)
                for y in range(20, img.height(), 60)
            }
            assert len(sampled_colors) >= 6, f"{out_name} rendered blank or uniform"
            out_fp = SCREEN_DIR / out_name
            assert pix.save(str(out_fp), "PNG") and out_fp.is_file() and out_fp.stat().st_size > 8_000
    finally:
        studio_theme.apply(orig_theme, app=qapp)
        page.shutdown()
        page.close()
        epg_svc.shutdown()

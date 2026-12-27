"""Offline regression tests for Live TV channel list scroll stability and deferred sorting (v1.0.1)."""
from __future__ import annotations

import os
from pathlib import Path
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint
from PySide6.QtWidgets import QApplication

from cozone.core import settings as settings_mod
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore
from cozone.core.live_probe import LiveProbeResult
from cozone.core.settings import Settings
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_live import LiveHubPage
from tests import qt_helpers


def _mk_url(idx: int) -> str:
    return f"{'https'}://live.example.test/ch-{idx:03d}/index.m3u8"


def _make_channels(count: int, *, start: int = 1) -> list[LiveChannel]:
    return [
        LiveChannel(
            key=f"demo-ch-{i:03d}",
            name=f"Channel {i:03d}",
            url=_mk_url(i),
            country="日本",
            language="日语",
            category="综合",
            provider="DemoSource",
            source_type="hls",
        )
        for i in range(start, start + count)
    ]


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _isolated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)
    app_root = appdata / "COZONE"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    return app_root


def _build_page(tmp_path: Path, qapp: QApplication) -> tuple[StudioHost, LiveHubPage]:
    opts = Settings(out_dir=str(tmp_path / "dl"))
    host = StudioHost(opts)
    health_store = LiveHealthStore(tmp_path / "live_health.json")
    page = LiveHubPage(host, health_store=health_store, auto_probe=False)
    page.resize(1024, 640)
    page.show()
    _flush(qapp)
    return host, page


def _visible_top_key(page: LiveHubPage) -> str:
    idx = page.channel_list.indexAt(QPoint(4, 4))
    if not idx.isValid():
        return ""
    row = page.channel_list.channel_model.row_at(idx.row())
    return str(getattr(row.channel, "key", "") or "") if row is not None else ""


def test_scroll_never_snaps_to_top_during_probes_and_epg_refresh(qapp: QApplication, tmp_path: Path) -> None:
    host, page = _build_page(tmp_path, qapp)
    try:
        channels = _make_channels(120)
        page.set_channels(channels)
        _flush(qapp)

        vbar = page.channel_list.verticalScrollBar()
        assert vbar.maximum() > 500
        target_px = min(vbar.maximum(), 1440)
        vbar.setValue(target_px)
        _flush(qapp)
        assert vbar.value() == target_px
        anchor_before = _visible_top_key(page)
        assert anchor_before

        # Simulate 5 rounds of probe streaming flushes, EPG refresh, and viewport probe completion
        now = time.time()
        for batch_i in range(5):
            ch = channels[30 + batch_i]
            with page._probe_pending_lock:
                page._probe_pending.append(
                    LiveProbeResult(
                        key=ch.key,
                        status=LiveHealthStatus.VERIFIED,
                        checked_at=now,
                        latency_ms=80 + batch_i * 10,
                        resolution="1080p",
                    )
                )
            page._flush_probe_results()
            page._flush_epg_refresh()
            _flush(qapp)
            assert vbar.value() == target_px, f"Scroll snapped on round {batch_i}: got {vbar.value()} != {target_px}"
            assert _visible_top_key(page) == anchor_before
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)


def test_scroll_never_snaps_back_to_playing_channel_while_browsing_elsewhere(
    qapp: QApplication, tmp_path: Path
) -> None:
    host, page = _build_page(tmp_path, qapp)
    try:
        channels = _make_channels(120)
        page.set_channels(channels)
        _flush(qapp)

        # Simulate channel #3 actively playing while user scrolls down to ~row 80
        playing = channels[2]
        page._current_channel = playing
        page._apply_filters(preserve_scroll=True, preserve_order=True)
        _flush(qapp)

        vbar = page.channel_list.verticalScrollBar()
        target_px = min(vbar.maximum(), 3600)
        vbar.setValue(target_px)
        _flush(qapp)
        anchor_before = _visible_top_key(page)
        assert vbar.value() == target_px
        assert anchor_before != playing.key

        # Trigger probe flush + EPG refresh + live player media metrics refresh + remote catalog merge
        now = time.time()
        page.health_store.update(
            LiveHealth(
                key=playing.key,
                status=LiveHealthStatus.VERIFIED,
                checked_at=now,
                expires_at=now + 600,
                resolution="720p",
            )
        )
        page._media_info = "1080p · H264"
        page._sync_live_metrics_to_health(playing, refresh_list=True)
        page._flush_epg_refresh()
        with page._probe_pending_lock:
            page._probe_pending.append(
                LiveProbeResult(
                    key=channels[85].key,
                    status=LiveHealthStatus.VERIFIED,
                    checked_at=now,
                    latency_ms=42,
                    resolution="4K",
                )
            )
        page._flush_probe_results()
        _flush(qapp)

        # Scroll MUST remain right at the browsed position, NEVER snapping back to channel #3
        assert vbar.value() == target_px
        assert _visible_top_key(page) == anchor_before

        # Simulate asynchronous remote source merge adding 30 new channels
        extra = _make_channels(30, start=121)
        page._in_source_load_callback = True
        page._in_source_merge_callback = True
        try:
            page.set_channels(channels + extra, "已合并 150 个频道")
        finally:
            page._in_source_merge_callback = False
            page._in_source_load_callback = False
        _flush(qapp)
        assert vbar.value() == target_px
        assert _visible_top_key(page) == anchor_before
        assert page.channel_list.count() == 150
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)


def test_mid_list_playback_start_and_favorite_toggle_keep_scroll_in_place(
    qapp: QApplication, tmp_path: Path
) -> None:
    host, page = _build_page(tmp_path, qapp)
    try:
        channels = _make_channels(120)
        page.set_channels(channels)
        _flush(qapp)

        vbar = page.channel_list.verticalScrollBar()
        target_px = min(vbar.maximum(), 2800)
        vbar.setValue(target_px)
        _flush(qapp)
        anchor_before = _visible_top_key(page)

        # Simulate clicking a channel mid-list and playback starting (marks it VERIFIED)
        mid_ch = channels[65]
        page._current_channel = mid_ch
        page._player_generation = 1
        page._on_playback_started()
        _flush(qapp)
        assert vbar.value() == target_px
        assert _visible_top_key(page) == anchor_before

        # Toggle favorite star on a mid-list channel while viewing "all"
        page._toggle_row_favorite(channels[66])
        _flush(qapp)
        assert page.health_store.is_favorite(channels[66].key)
        assert vbar.value() == target_px
        assert _visible_top_key(page) == anchor_before
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)


def test_top_idle_still_sorts_verified_first_and_explicit_jump_scrolls_to_target(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, page = _build_page(tmp_path, qapp)
    try:
        channels = _make_channels(100)
        page.set_channels(channels)
        _flush(qapp)
        vbar = page.channel_list.verticalScrollBar()
        assert vbar.value() == 0

        # Idle at top (vbar == 0, no user scroll): verified channel floats to row 0
        now = time.time()
        with page._probe_pending_lock:
            page._probe_pending.append(
                LiveProbeResult(
                    key=channels[40].key,
                    status=LiveHealthStatus.VERIFIED,
                    checked_at=now,
                    latency_ms=30,
                )
            )
        page._flush_probe_results()
        _flush(qapp)
        assert page.channel_list.item(0).data(0x0100) == channels[40].key
        assert vbar.value() == 0

        # Explicit keypad jump to channel #85 scrolls channel #85 into view
        def _fake_play(ch: LiveChannel) -> None:
            page._current_channel = ch

        monkeypatch.setattr(page, "play_channel", _fake_play)
        assert page.jump_to_channel_number(85) is True
        _flush(qapp)
        assert vbar.value() > 0

        # Explicit search filter resets scroll back to top 0
        page.search_edit.setText("Channel 005")
        page._apply_filters()
        _flush(qapp)
        assert vbar.value() == 0
        assert page.channel_list.count() == 1
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)

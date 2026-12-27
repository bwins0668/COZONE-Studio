"""COZONE Studio v1.1.5 S15 regression suite:
- LiveHubPage 11-QTimer hygiene (0 background ticks when hidden, smooth showEvent resume, PiP continuity)
- Human-centered Live UX: "最近常看" quick-access filter pill & persistent recent channel ID tracking
- Subtle 2px elapsed EPG program progress bar in live_list_view.py (timestamp-driven, WCAG 4-theme, _ensure_min_contrast)
- 150% DPI margin & zero-clipping layout audit across LiveHubPage states
- Zero #hex QSS, setToolTip <= 20 non-whitespace chars, atomic caching & existing channel sources intact
- Offscreen 1280x820 obsidian & alabaster Live workspace screenshots
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QRect, QTimer, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QHideEvent, QImage, QPainter, QShowEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QLabel,
    QPushButton,
    QStyleOptionViewItem,
    QWidget,
)

from cozone.core import live_catalog, live_epg
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import ChannelEpgSnapshot, EpgProgram, LiveEpgService
from cozone.core.live_health import (
    LiveHealthStatus,
    LiveHealthStore,
    load_live_prefs,
    save_live_prefs,
)
from cozone.gui.studio import live_list_view as live_list_view_mod
from cozone.gui.studio.live_list_view import (
    LiveChannelDelegate,
    VirtualChannelListView,
    VirtualChannelRow,
    _ensure_min_contrast,
    contrast_ratio,
)
from cozone.gui.studio.page_live import LiveHubPage
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.qt_helpers import qapp as _shared_qapp

REPO_ROOT = Path(__file__).resolve().parents[1]
SCREEN_DIR = Path(r"D:\cozone-build\verify-115\screens")


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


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
        self._slots.append(slot)

    def emit(self, *args) -> None:
        for slot in list(self._slots):
            slot(*args)


class _MockLivePlayer(QWidget):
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
        self.played_keys: list[str] = []
        self.played_urls: list[str] = []
        self.playing = False
        self.stop_calls = 0
        self.shutdown_calls = 0
        self.generation = 0
        self.is_fullscreen = False
        self._recorder = None

    def set_live_mode(self, active: bool) -> None:
        self.live_mode = bool(active)

    def set_live_channel(self, title: str) -> None:
        self.live_title = title

    def set_live_lines(self, lines: list[tuple[str, str]], active_key: str = "") -> None:
        self.live_lines = list(lines)
        self.active_line_key = active_key

    def play_episode(self, item, route, episode, *, headers=None) -> bool:
        _ = (route, headers)
        self.played_keys.append(str(item.title))
        self.played_urls.append(str(episode.url))
        self.playing = True
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)
        return True

    def current_position_ms(self) -> int:
        return 1200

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
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.stop_playback()


def _install_mock_player(page: LiveHubPage) -> _MockLivePlayer:
    player = _MockLivePlayer()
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
# 1. Static Hygiene: Zero #hex QSS, Tooltip <= 20 chars, LF, _ensure_min_contrast
# ---------------------------------------------------------------------------


def test_s15_static_hygiene_zero_hex_tooltips_lf_and_contrast_alias() -> None:
    hex_pat = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b")
    owned = (
        "cozone/gui/studio/page_live.py",
        "cozone/gui/studio/live_list_view.py",
        "cozone/core/live_epg.py",
        "cozone/core/live_health.py",
        "tests/test_v115_s15_live_ux_fluency.py",
    )
    for rel in owned:
        fp = REPO_ROOT / rel
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{rel} contains CRLF line endings"
        if rel.startswith("cozone/gui/"):
            text = raw.decode("utf-8")
            hits = hex_pat.findall(text)
            assert not hits, f"{rel} contains hardcoded #hex colors: {hits}"

    # Verify _ensure_min_contrast alias remains exported and satisfies WCAG >= 4.6:1
    assert callable(_ensure_min_contrast)
    assert getattr(live_list_view_mod, "_ensure_min_contrast") is _ensure_min_contrast
    fg = _ensure_min_contrast(QColor(120, 120, 120), QColor(20, 20, 24), 4.6)
    assert contrast_ratio(fg, QColor(20, 20, 24)) >= 4.6

    # Verify all literal setToolTip strings in page_live.py <= 20 non-whitespace chars
    page_src = (REPO_ROOT / "cozone/gui/studio/page_live.py").read_text(encoding="utf-8")
    tree = ast.parse(page_src)
    qtimer_ctors = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "QTimer"
    ]
    assert len(qtimer_ctors) == 11, f"Expected 11 QTimer instantiations in page_live.py, found {len(qtimer_ctors)}"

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
            assert len(compact) <= 20, f"Tooltip at line {node.lineno} exceeds 20 chars: {node.args[0].value!r}"


# ---------------------------------------------------------------------------
# 2. 11-QTimer Hygiene: 0 Ticks When Hidden, Smooth showEvent Resume, PiP Safe
# ---------------------------------------------------------------------------


def test_s15_all_11_timers_stop_cleanly_on_hide_zero_ticks_and_resume_on_show(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LiveHealthStore(tmp_path / "health.json")
    prefs_fp = tmp_path / "prefs.json"
    epg_svc = LiveEpgService(cache_path=tmp_path / "epg.json", logo_dir=tmp_path / "logos")
    page = LiveHubPage(
        _Host(),
        health_store=store,
        epg_service=epg_svc,
        auto_probe=False,
        prefs_path=prefs_fp,
    )
    page.resize(1200, 760)
    page.show()
    _flush(qapp)

    now = time.time()
    ch1 = _make_channel("ch1", name="CCTV-1 综合")
    ch2 = _make_channel("ch2", name="NHK World", country="日本")
    page.set_channels((ch1, ch2))

    # Schedule an EPG reminder (11th QTimer)
    future_prog = EpgProgram(title="整点新闻", start_ts=now + 120.0, stop_ts=now + 3600.0)
    monkeypatch.setattr(
        page.epg_service,
        "get_snapshot",
        lambda _c: ChannelEpgSnapshot(now_playing=None, next_playing=future_prog),
    )
    assert page.schedule_next_program(ch1, record=False) is True

    # Attach fake active recorder to test _rec_monitor_timer resume on showEvent
    fake_rec = SimpleNamespace(active=True, output_path=tmp_path / "rec.mp4", stop=lambda **_kw: None)
    page._scheduled_recorders.append(fake_rec)

    # Start ALL 11 QTimers on LiveHubPage with short intervals to prove 0 ticks occur while hidden
    all_timers = page._all_page_timers()
    assert len(all_timers) == 11
    ticks: list[int] = []
    for idx, tmr in enumerate(all_timers):
        tmr.timeout.connect(lambda i=idx: ticks.append(i))
        tmr.start(35 if idx < 10 else 120_000)
        assert tmr.isActive(), f"Timer #{idx} should be active before hideEvent"

    try:
        # Leave / hide Live workspace
        page.hide()
        _flush(qapp)

        assert page._page_hidden is True
        active_after_hide = [t for t in page._all_page_timers() if t.isActive()]
        assert active_after_hide == [], f"Active page timers leaked after hide: {active_after_hide}"
        active_child_timers = [t for t in page.findChildren(QTimer) if t.isActive()]
        assert active_child_timers == [], f"Active child QTimers leaked after hide: {active_child_timers}"
        assert page._keypad_buffer == ""

        # Trigger events that could wake UI/OSD/EPG poll timers while hidden
        ticks.clear()
        page._on_epg_refreshed()
        page._on_channel_hovered(ch2)
        page._schedule_viewport_probe()
        QTest.qWait(160)
        _flush(qapp)

        assert ticks == [], f"Background QTimer ticks fired while Live workspace was hidden: {ticks}"
        assert [t for t in page.findChildren(QTimer) if t.isActive()] == []
        assert page._epg_refresh_pending_on_show is True

        # Return / show Live workspace: timers resume cleanly
        page._auto_probe = True
        page.show()
        _flush(qapp)

        assert page._page_hidden is False
        assert page._bg_health_timer.isActive() is True
        assert page._rec_monitor_timer.isActive() is True
        rem_timers = [entry["timer"] for entry in page._epg_reminders.values()]
        assert len(rem_timers) == 1 and rem_timers[0].isActive() is True
        assert page._epg_refresh_pending_on_show is False
    finally:
        page._scheduled_recorders.clear()
        page._auto_probe = False
        page.shutdown()
        page.close()
        epg_svc.shutdown()


def test_s15_hide_and_show_preserves_active_pip_without_disrupting_playback(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-pip.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-pip.json")
    page.resize(1160, 740)
    page.show()
    _flush(qapp)
    player = _install_mock_player(page)
    ch = _make_channel("cctv1", name="CCTV-1 综合")

    try:
        page.set_channels((ch,))
        page.play_channel(ch)
        player.live_playback_started.emit(player.generation)
        _flush(qapp)

        assert page._failover_watchdog.isActive() is True
        assert player.playing is True
        stops_before = player.stop_calls

        # Mark PiP active, then leave Live workspace via hideEvent
        page._pip_keep_alive = True
        page.hideEvent(QHideEvent())
        _flush(qapp)

        # Playback MUST stay alive for PiP while ALL LiveHubPage QTimers stop (0 ticks)
        assert player.stop_calls == stops_before, "Active PiP playback must not be stopped on hideEvent"
        assert player.playing is True
        assert page._current_channel is ch
        assert [t for t in page._all_page_timers() if t.isActive()] == []
        assert page._resume_watchdog_on_show is True

        # Returning to Live workspace smoothly resumes watchdog without restarting or stopping PiP
        page.showEvent(QShowEvent())
        _flush(qapp)
        assert player.stop_calls == stops_before
        assert player.playing is True
        assert page._current_channel is ch
        assert page._failover_watchdog.isActive() is True
    finally:
        page._pip_keep_alive = False
        page.shutdown()
        page.close()


def test_s15_hide_during_deferred_seed_load_resumes_cleanly_on_next_show(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cozone.gui.studio.page_live as page_live_mod

    monkeypatch.setattr(page_live_mod, "probe_channels", lambda *_a, **_k: ())
    store = LiveHealthStore(tmp_path / "health-seed.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=True, prefs_path=tmp_path / "prefs-seed.json")
    page.resize(1160, 740)
    try:
        # Show starts 16ms deferred seed timer; immediately hide before it fires
        page.show()
        assert page._seed_load_timer.isActive() is True
        page.hide()
        assert page._seed_load_timer.isActive() is False
        assert page._seed_loaded is False, "Interrupted seed load must reset _seed_loaded for next showEvent"
        QTest.qWait(50)
        _flush(qapp)
        assert page._channels == []

        # Re-showing cleanly restarts seed load and populates channels
        page.show()
        assert page._seed_load_timer.isActive() is True
        deadline = time.monotonic() + 2.0
        while not page._channels and time.monotonic() < deadline:
            QTest.qWait(20)
            _flush(qapp)
        assert len(page._channels) > 0
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 3. "最近常看" Quick-Access Filter Pill & Persistent Recent Channel Tracking
# ---------------------------------------------------------------------------


def test_s15_recent_filter_pill_tracks_filters_and_persists_channel_ids(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-recent.json")
    prefs_fp = tmp_path / "prefs-recent.json"
    ch1 = _make_channel("ch-cctv1", name="CCTV-1 综合", country="中国大陆", category="综合频道")
    ch2 = _make_channel("ch-nhk", name="NHK World", country="日本", category="新闻资讯")
    ch3 = _make_channel("ch-tvbs", name="TVBS 新闻台", country="台湾", category="新闻资讯")
    ch4 = _make_channel("ch-bbc", name="BBC News", country="英国", category="新闻资讯")

    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=prefs_fp)
    page.resize(1200, 760)
    page.show()
    _flush(qapp)
    _install_mock_player(page)

    try:
        page.set_channels((ch1, ch2, ch3, ch4))
        assert page.recent_filter_pill.isVisible()
        assert page.recent_filter_pill.text() == "最近常看"
        assert page.recent_filter_pill.isCheckable()

        # Before tuning any channel, activating "最近常看" shows friendly empty guidance
        page.recent_filter_pill.setChecked(True)
        _flush(qapp)
        assert page.channel_list.count() == 0
        assert page.channel_list_stack.currentWidget() is page.channel_empty_state
        assert "暂无最近常看记录" in page.channel_empty_state.title_lbl.text()

        # Clicking primary CTA returns cleanly to full channel list
        page.channel_empty_state.action_btn.click()
        _flush(qapp)
        assert page.recent_filter_pill.isChecked() is False
        assert page.channel_list.count() == 4

        # Tune ch3 -> ch1 -> ch2 -> ch1 (dedup + MRU order: ch1, ch2, ch3)
        page.play_channel(ch3)
        page.play_channel(ch1)
        page.play_channel(ch2)
        page.play_channel(ch1)
        _flush(qapp)
        assert page.recent_channel_ids() == ("ch-cctv1", "ch-nhk", "ch-tvbs")

        # Activate "最近常看" pill -> filters to 3 tuned channels in MRU order
        page.recent_filter_pill.setChecked(True)
        _flush(qapp)
        assert page.channel_list.count() == 3
        visible_keys = [page.channel_list.item(i).data(Qt.UserRole) for i in range(3)]
        assert visible_keys == ["ch-cctv1", "ch-nhk", "ch-tvbs"]

        # Sub-filtering inside "最近常看" narrows results and handles zero-match cleanly
        page.search_edit.setText("不存在频道XYZ")
        page._apply_filters()
        _flush(qapp)
        assert page.channel_list.count() == 0
        assert "最近常看" in page.channel_empty_state.title_lbl.text()
        assert page.channel_empty_state.action_btn.text() == "查看全部最近常看"
        page.channel_empty_state.action_btn.click()
        _flush(qapp)
        assert page.recent_filter_pill.isChecked() is True
        assert page.channel_list.count() == 3

        # Switching availability dropdown to favorites unchecks recent pill cleanly
        page.availability_combo.setCurrentIndex(page.availability_combo.findData("favorite"))
        _flush(qapp)
        assert page.recent_filter_pill.isChecked() is False

        # Re-checking recent pill resets availability dropdown to "all"
        page.recent_filter_pill.setChecked(True)
        _flush(qapp)
        assert page.availability_combo.currentData() == "all"
        assert page.channel_list.count() == 3

        # Persisted atomically in live-prefs.json with zero .tmp leaks
        disk = load_live_prefs(prefs_fp)
        assert disk["recent_channel_ids"] == ["ch-cctv1", "ch-nhk", "ch-tvbs"]
        assert list(prefs_fp.parent.glob("*.tmp")) == []
    finally:
        page.shutdown()
        page.close()

    # Fresh page instance hydrates recent_channel_ids cleanly
    page2 = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=prefs_fp)
    try:
        assert page2.recent_channel_ids() == ("ch-cctv1", "ch-nhk", "ch-tvbs")
        page2.set_channels((ch1, ch2, ch3, ch4))
        page2.set_recent_filter_active(True)
        _flush(qapp)
        assert [page2.channel_list.item(i).data(Qt.UserRole) for i in range(page2.channel_list.count())] == [
            "ch-cctv1",
            "ch-nhk",
            "ch-tvbs",
        ]
    finally:
        page2.shutdown()
        page2.close()


# ---------------------------------------------------------------------------
# 4. Subtle 2px Elapsed EPG Progress Bar in live_list_view.py (4 Themes x HiDPI)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_s15_epg_2px_progress_bar_timestamps_wcag_and_pixel_rendering(
    qapp: QApplication, theme_name: str
) -> None:
    orig_theme = studio_theme.name
    try:
        studio_theme.apply(theme_name, app=qapp)
        qapp.processEvents()

        delegate = LiveChannelDelegate()
        pal = delegate.resolved_palette()

        # WCAG contrast check for 2px progress fill against every row background AND track
        for bg_key in ("row_bg", "hover_bg", "selected_bg", "active_bg", "epg_progress_track"):
            ratio = contrast_ratio(pal["epg_progress_fill"], pal[bg_key])
            assert ratio >= 4.5, f"{theme_name}: epg_progress_fill on {bg_key} contrast {ratio:.2f} < 4.5"

        now = 1_800_000_600.0
        row_with_ts = VirtualChannelRow(
            channel=_make_channel("epg-ok", name="CCTV-1 综合"),
            status_key="verified",
            status_label="可用",
            resolution="1080P",
            is_favorite=False,
            is_active=False,
            tooltip="",
            epg_now="晚间新闻联播",
            epg_progress=-1.0,  # Intentionally unset to prove start/end timestamps drive progress!
            epg_start_ts=now - 600.0,
            epg_stop_ts=now + 1200.0,
        )
        row_no_ts = VirtualChannelRow(
            channel=_make_channel("epg-none", name="无节目单频道"),
            status_key="unknown",
            status_label="未检测",
            resolution="",
            is_favorite=False,
            is_active=False,
            tooltip="",
            epg_now="",
            epg_progress=-1.0,
            epg_start_ts=0.0,
            epg_stop_ts=0.0,
        )
        assert delegate.resolve_epg_progress(row_with_ts, now_ts=now) == pytest.approx(1.0 / 3.0, abs=1e-4)
        assert delegate.resolve_epg_progress(row_with_ts, now_ts=now - 600.0) == pytest.approx(0.0)
        assert delegate.resolve_epg_progress(row_with_ts, now_ts=now + 1800.0) == pytest.approx(1.0)
        assert delegate.resolve_epg_progress(row_no_ts, now_ts=now) == -1.0

        # Render both rows to offscreen QImage and verify 2px bar pixels are painted ONLY when timestamps exist
        view = VirtualChannelListView()
        try:
            now_live = time.time()
            row_live_ts = VirtualChannelRow(
                channel=_make_channel("epg-live", name="CCTV-1 综合"),
                status_key="verified",
                status_label="可用",
                resolution="1080P",
                is_favorite=False,
                is_active=False,
                tooltip="",
                epg_now="晚间新闻联播",
                epg_progress=-1.0,
                epg_start_ts=now_live - 900.0,
                epg_stop_ts=now_live + 900.0,
            )
            view.set_rows([row_live_ts, row_no_ts], preserve_scroll=False)
            metrics = delegate.compute_metrics(view.font())
            assert metrics.progress_height == 2
            row_rect = QRect(0, 0, 360, metrics.row_height)
            bar_rect = delegate.epg_progress_bar_rect(row_rect, metrics)
            assert bar_rect.height() == 2
            assert bar_rect.top() > metrics.epg_top + metrics.epg_height - 1
            assert bar_rect.bottom() <= metrics.row_height - 2

            def _paint_row(idx_row: int) -> QImage:
                img = QImage(360, metrics.row_height, QImage.Format_ARGB32)
                img.fill(pal["row_bg"])
                opt = QStyleOptionViewItem()
                opt.rect = QRect(row_rect)
                opt.font = view.font()
                p = QPainter(img)
                delegate.paint(p, opt, view.channel_model.index(idx_row, 0))
                p.end()
                return img

            img_with = _paint_row(0)
            img_without = _paint_row(1)

            # Sample inside elapsed fill (~25% width) and remaining track (~75% width) on bar centerline
            mid_y = bar_rect.top()
            fill_x = bar_rect.left() + bar_rect.width() // 4
            track_x = bar_rect.left() + (bar_rect.width() * 3) // 4
            assert img_with.pixelColor(fill_x, mid_y) != pal["row_bg"], f"{theme_name}: fill pixel missing"
            assert img_with.pixelColor(track_x, mid_y) != pal["row_bg"], f"{theme_name}: track pixel missing"
            assert img_with.pixelColor(fill_x, mid_y) != img_with.pixelColor(track_x, mid_y)
            assert img_without.pixelColor(fill_x, mid_y) == pal["row_bg"], f"{theme_name}: bar drawn without EPG"
        finally:
            view.close()
    finally:
        studio_theme.apply(orig_theme, app=qapp)


# ---------------------------------------------------------------------------
# 5. 150% DPI Left/Right Content Margins & Zero-Clipping Layout Audit
# ---------------------------------------------------------------------------


def test_s15_150_dpi_margins_and_zero_label_clipping(
    qapp: QApplication, tmp_path: Path
) -> None:
    orig_theme = studio_theme.name
    orig_font = QFont(qapp.font())
    orig_qss = qapp.styleSheet()
    store = LiveHealthStore(tmp_path / "health-dpi.json")
    page = None
    try:
        studio_theme.apply("obsidian", app=qapp)
        qss_150 = re.sub(
            r"font-size:\s*([0-9.]+)pt",
            lambda m: f"font-size: {float(m.group(1)) * 1.5:.1f}pt",
            qapp.styleSheet(),
        )
        qapp.setStyleSheet(qss_150)
        f150 = QFont(qapp.font())
        f150.setPointSizeF(round(9.5 * 1.5, 2))
        qapp.setFont(f150)

        page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-dpi.json")
        page.resize(1280, 820)
        page.show()

        # Verify balanced left/right content margins
        margins = page._root_layout.contentsMargins()
        assert margins.left() == margins.right() and margins.left() >= 14
        stage_m = page.stage_panel.layout().contentsMargins()
        assert stage_m.left() == stage_m.right() and stage_m.left() >= 12

        now = time.time()
        ch1 = _make_channel("cctv1", name="CCTV-1 综合频道高清")
        ch2 = _make_channel("nhk", name="NHK World", country="日本")
        store.record_probe(
            "cctv1",
            status=LiveHealthStatus.VERIFIED,
            latency_ms=68,
            resolution="3840x2160",
            codec="h265",
            bitrate=12_800_000,
            tested_at=now,
        )
        page.set_channels((ch1, ch2), "正在播放「CCTV-1 综合频道高清」 · 起播 0.8 秒")
        page._record_recent_channel(ch1)
        page._current_channel = ch1
        page._show_failover_banner("主源连接超时，已自动切换至备用源 1/3", all_failed=True)
        page._policy_toggle_btn.setChecked(True)
        page.live_rec_cancel_btn.show()
        page._update_stage_panel()
        page.epg_now_lbl.setText("正在播出 · 19:00–19:30  中央广播电视总台晚间新闻联播特别报道")
        page.epg_next_lbl.setText("接下来 · 19:30–20:00  焦点访谈深度专题节目")
        page.detail_latency_lbl.setText("延迟：142 ms · 起播 1.8s")
        page.detail_route_lbl.setText("线路：1/3 · 直连")
        _flush(qapp, ticks=6)

        def _assert_zero_clips(label: str) -> None:
            clips: list[str] = []
            for cls in (QLabel, QPushButton, QCheckBox):
                for w in page.findChildren(cls):
                    if not w.isVisible():
                        continue
                    txt = w.text().strip()
                    if not txt:
                        continue
                    fm = QFontMetrics(w.font())
                    th = fm.height()
                    tw = fm.horizontalAdvance(txt)
                    sh = w.sizeHint()
                    is_wrap = bool(getattr(w, "wordWrap", lambda: False)())
                    h_clip = w.height() < th or (isinstance(w, QPushButton) and w.height() < sh.height() - 1)
                    w_clip = (not is_wrap) and (
                        w.width() < tw or (isinstance(w, QPushButton) and w.width() < sh.width() - 2)
                    )
                    if h_clip or w_clip:
                        clips.append(
                            f"{cls.__name__}({txt!r}): {w.width()}x{w.height()} < hint {sh.width()}x{sh.height()} / text {tw}x{th}"
                        )
            assert clips == [], f"150% DPI clipping in {label}: {clips}"

        _assert_zero_clips("1280x820 active playback")

        page.recent_filter_pill.setChecked(True)
        _flush(qapp)
        _assert_zero_clips("1280x820 recent filter")

        page.resize(1120, 760)
        _flush(qapp)
        _assert_zero_clips("1120x760 recent filter")

        page._switch_side_tab(1)
        _flush(qapp)
        _assert_zero_clips("1120x760 directory tab")
    finally:
        if page is not None:
            page.shutdown()
            page.close()
        qapp.setFont(orig_font)
        qapp.setStyleSheet(orig_qss)
        studio_theme.apply(orig_theme, app=qapp)


# ---------------------------------------------------------------------------
# 6. Atomic Caching & Existing Channel Sources Intact (live_epg & live_health)
# ---------------------------------------------------------------------------


def test_s15_epg_health_atomic_caching_and_channel_sources_intact(tmp_path: Path) -> None:
    assert len(live_epg.DEFAULT_EPG_GUIDES) >= 5
    assert len(live_epg.REGIONAL_EPG_GUIDES) >= 8
    assert len(live_epg.VERIFIED_EPG_MIRROR_POOL) >= 10
    assert len(live_catalog.GLOBAL_PUBLIC_SOURCES) >= 15
    assert len(live_catalog.FEATURED_LIVE_CHANNELS) >= 10
    assert not hasattr(live_catalog, "JAPAN_OFFICIAL_CHANNELS")
    assert not hasattr(live_catalog, "MACAU_OFFICIAL_CHANNELS")
    assert len(live_catalog.MAINLAND_VERIFIED_CHANNELS) >= 10
    assert len(live_catalog.RADIO_COMPANION_CHANNELS) >= 5

    now = time.time()
    cache_fp = tmp_path / "epg-cache.json"
    epg = LiveEpgService(cache_path=cache_fp, logo_dir=tmp_path / "logos")
    try:
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?><tv>'
            '<channel id="cctv1"><display-name>CCTV-1 综合</display-name></channel>'
            f'<programme start="{_fmt_utc(now - 600)}" stop="{_fmt_utc(now + 1200)}" channel="cctv1">'
            "<title>新闻联播</title></programme>"
            "</tv>"
        ).encode("utf-8")
        assert epg.ingest_xmltv_bytes(xml, feed_key="cn", now_ts=now) == 1
        assert epg.save_cache(now_ts=now) is True
        assert cache_fp.is_file()
        assert list(tmp_path.glob("*.tmp")) == []
    finally:
        epg.shutdown()

    health_fp = tmp_path / "health.json"
    prefs_fp = tmp_path / "prefs.json"
    store = LiveHealthStore(health_fp)
    store.record_probe("cctv1", status=LiveHealthStatus.VERIFIED, latency_ms=55, tested_at=now)
    assert save_live_prefs({"recent_channel_ids": ["cctv1"]}, prefs_fp) is True
    assert health_fp.is_file() and prefs_fp.is_file()
    assert list(tmp_path.glob("*.tmp")) == []
    assert load_live_prefs(prefs_fp)["recent_channel_ids"] == ["cctv1"]


# ---------------------------------------------------------------------------
# 7. Offscreen 1280x820 Obsidian & Alabaster Live Screenshots
# ---------------------------------------------------------------------------


def test_s15_render_1280x820_obsidian_and_alabaster_screenshots(
    qapp: QApplication, tmp_path: Path
) -> None:
    SCREEN_DIR.mkdir(parents=True, exist_ok=True)
    orig_theme = studio_theme.name
    now = time.time()

    epg_svc = LiveEpgService(cache_path=tmp_path / "epg-shot.json", logo_dir=tmp_path / "logos-shot")
    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="cctv1"><display-name>CCTV-1 综合</display-name></channel>'
        '<channel id="nhk"><display-name>NHK World</display-name></channel>'
        '<channel id="tvbs"><display-name>TVBS 新闻台</display-name></channel>'
        '<channel id="bbc"><display-name>BBC News</display-name></channel>'
        f'<programme start="{_fmt_utc(now - 1200)}" stop="{_fmt_utc(now + 600)}" channel="cctv1">'
        "<title>晚间新闻联播</title></programme>"
        f'<programme start="{_fmt_utc(now + 600)}" stop="{_fmt_utc(now + 2400)}" channel="cctv1">'
        "<title>焦点访谈</title></programme>"
        f'<programme start="{_fmt_utc(now - 900)}" stop="{_fmt_utc(now + 1800)}" channel="nhk">'
        "<title>NHK Newsline</title></programme>"
        f'<programme start="{_fmt_utc(now - 300)}" stop="{_fmt_utc(now + 1500)}" channel="tvbs">'
        "<title>整点焦点新闻</title></programme>"
        f'<programme start="{_fmt_utc(now - 1500)}" stop="{_fmt_utc(now + 300)}" channel="bbc">'
        "<title>BBC World News</title></programme>"
        "</tv>"
    ).encode("utf-8")
    epg_svc.ingest_xmltv_bytes(xml_bytes, feed_key="s15", now_ts=now)

    store = LiveHealthStore(tmp_path / "health-shot.json")
    channels = (
        _make_channel(
            "cctv1",
            name="CCTV-1 综合",
            country="中国大陆",
            category="综合频道",
            backup_urls=("https://93.184.216.34/cctv1-b2.m3u8", "https://93.184.216.34/cctv1-b3.m3u8"),
        ),
        _make_channel(
            "nhk",
            name="NHK World",
            country="日本",
            category="新闻资讯",
            backup_urls=("https://93.184.216.34/nhk-b2.m3u8",),
        ),
        _make_channel("tvbs", name="TVBS 新闻台", country="台湾", category="新闻资讯"),
        _make_channel("bbc", name="BBC News", country="英国", category="新闻资讯"),
        _make_channel("doc4k", name="纪实人文 4K", country="中国大陆", category="纪录科教"),
    )
    store.record_probe("cctv1", status=LiveHealthStatus.VERIFIED, latency_ms=64, resolution="3840x2160", codec="h265", bitrate=12_400_000, tested_at=now)
    store.record_probe("nhk", status=LiveHealthStatus.VERIFIED, latency_ms=138, resolution="1920x1080", codec="h264", bitrate=5_200_000, tested_at=now)
    store.record_probe("tvbs", status=LiveHealthStatus.REACHABLE, latency_ms=480, resolution="1920x1080", tested_at=now)
    store.record_probe("bbc", status=LiveHealthStatus.REACHABLE, latency_ms=1120, resolution="1280x720", tested_at=now)
    store.toggle_favorite("cctv1")

    page = LiveHubPage(
        _Host(),
        health_store=store,
        epg_service=epg_svc,
        auto_probe=False,
        prefs_path=tmp_path / "prefs-shot.json",
    )
    try:
        page.resize(1280, 820)
        page.show()
        page.set_channels(channels, "已加载 5 个频道")
        # Record 4 recently tuned channels and activate the "最近常看" quick-access filter pill
        for ch in (channels[3], channels[2], channels[1], channels[0]):
            page._record_recent_channel(ch)
        page.set_recent_filter_active(True)
        page._focused_channel = channels[0]
        page._update_stage_panel()
        _flush(qapp, ticks=6)

        row0 = page.channel_list.channel_model.row_at(0)
        assert row0 is not None
        assert row0.epg_start_ts > 0.0 and row0.epg_stop_ts > row0.epg_start_ts

        for theme_name, out_name in (
            ("obsidian", "S15_live_obsidian.png"),
            ("alabaster", "S15_live_alabaster.png"),
        ):
            studio_theme.apply(theme_name, app=qapp)
            page.channel_list.apply_theme()
            page._refresh_theme_icons()
            _flush(qapp, ticks=6)
            pix = page.grab()
            img = pix.toImage()
            assert img.width() == 1280 and img.height() == 820
            sampled = {
                img.pixelColor(x, y).name()
                for x in range(20, img.width(), 60)
                for y in range(20, img.height(), 60)
            }
            assert len(sampled) >= 6, f"{out_name} rendered blank or uniform"
            out_fp = SCREEN_DIR / out_name
            assert pix.save(str(out_fp), "PNG") and out_fp.is_file() and out_fp.stat().st_size > 8_000
    finally:
        studio_theme.apply(orig_theme, app=qapp)
        page.shutdown()
        page.close()
        epg_svc.shutdown()

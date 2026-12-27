"""v1.5.0 E15 regression suite:
- Click-to-jump + wheel fine-step horizontal volume slider (studioLiveStageVolSlider & every QSlider in page_live.py)
- Left-column duplicate primary Play/Stop removal with calm playback-strategy summary strip & backward-compatible helpers
- Backspace ping-pong channel recall (A <-> B) across video stage focus, fullscreen, and YouTube live transitions,
  with top-level Qt.Tool stage OSD ("回看上一台：<台名>") and right-stage compact "回看" quick pill button
- Visible-only 15s EPG progress ticker (_epg_tick_timer, 15_000ms): 0 background CPU in hideEvent & window minimize,
  instant showEvent refresh, real-time remaining minutes, automatic top-of-hour programme rollover, and fullscreen EPG mini-bar
- Dual-theme (obsidian & alabaster) WCAG >= 4.5:1 contrast, 150%/200% DPI zero-clipping & static hygiene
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

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QFont, QFontMetrics, QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QLabel,
    QMainWindow,
    QPushButton,
    QSlider,
    QWidget,
)

from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import LiveEpgService
from cozone.core.live_health import LiveHealthStatus, LiveHealthStore
from cozone.core.live_youtube_resolver import YouTubeLiveResolveResult
from cozone.gui.studio.live_list_view import contrast_ratio
from cozone.gui.studio.page_live import (
    EPG_TICK_INTERVAL_MS,
    LiveHubPage,
    _LiveClickJumpSlider,
)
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


class _MockE15Player(QWidget):
    def __init__(self, *, with_top_bar: bool = False) -> None:
        super().__init__()
        self.setFocusPolicy(Qt.StrongFocus)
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
        self.pip_requested = _SignalStub()
        self._video_widget = QWidget(self)
        self._video_widget.setFocusPolicy(Qt.StrongFocus)
        self._stage_stack = QWidget(self)
        self._stage_stack.setFocusPolicy(Qt.StrongFocus)
        if with_top_bar:
            self._top_bar = QWidget(self)
            self._top_bar.setFixedHeight(36)
        self.mute_btn = QPushButton("", self)
        self.mute_btn.setCheckable(True)
        self.played_urls: list[str] = []
        self.played_titles: list[str] = []
        self.playing = False
        self.is_fullscreen = False
        self.volume_val = 85
        self._playback_generation = 0

    def set_live_mode(self, active: bool) -> None:
        self._live_mode = bool(active)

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
        self._playback_generation += 1
        self.playback_generation_changed.emit(self._playback_generation)
        return True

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
        if hasattr(self, "_top_bar"):
            self._top_bar.setVisible(True)

    def toggle_fullscreen(self) -> None:
        self.is_fullscreen = not self.is_fullscreen
        self.set_fullscreen_state(self.is_fullscreen)
        self.fullscreen_toggled.emit(self.is_fullscreen)

    def exit_fullscreen(self) -> None:
        if self.is_fullscreen:
            self.is_fullscreen = False
            self.fullscreen_toggled.emit(False)

    def stop_playback(self, *, keep_fullscreen: bool = False) -> None:
        _ = keep_fullscreen
        self.playing = False
        self._playback_generation += 1
        self.playback_generation_changed.emit(self._playback_generation)

    def shutdown(self) -> None:
        self.stop_playback()


def _install_mock_player(page: LiveHubPage, *, with_top_bar: bool = False) -> _MockE15Player:
    player = _MockE15Player(with_top_bar=with_top_bar)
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
    source_type: str = "hls",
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
        source_type=source_type,
    )
    if backup_urls:
        object.__setattr__(ch, "backup_urls", tuple(backup_urls))
    return ch


# ---------------------------------------------------------------------------
# 1. Static Hygiene: Zero Plain QSlider, Pure-Native, 0 Hex, 0 Broad Except, <=20 Tooltips
# ---------------------------------------------------------------------------


def test_e15_static_hygiene_and_click_jump_slider_adoption() -> None:
    hex_pat = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b")
    webengine_pat = re.compile(r"QWebEngine|QtWebEngine|_ensure_browser|open_official")
    raw = (REPO_ROOT / "cozone/gui/studio/page_live.py").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    src = raw.decode("utf-8")
    assert "shiboken6.isValid" in src
    assert not hex_pat.findall(src), f"Hardcoded #hex found: {hex_pat.findall(src)}"
    assert not webengine_pat.search(src), "Must remain 100% pure-native (0 WebEngine)"

    tree = ast.parse(src)
    plain_qslider_calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "QSlider"
    ]
    assert plain_qslider_calls == [], f"Found raw QSlider() calls in page_live.py: {plain_qslider_calls}"

    qtimer_ctors = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "QTimer"
    ]
    assert len(qtimer_ctors) == 11

    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            tname = ast.unparse(node.type) if node.type is not None else "bare"
            assert tname not in {"bare", "Exception", "BaseException"}
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setToolTip"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            compact = re.sub(r"\s+", "", node.args[0].value)
            assert len(compact) <= 20, f"Tooltip > 20 chars at line {node.lineno}: {node.args[0].value!r}"


# ---------------------------------------------------------------------------
# 2. Click-to-Jump + Wheel Fine-Step Volume Slider & Left-Column Cleanup (§3)
# ---------------------------------------------------------------------------


def test_e15_click_to_jump_volume_slider_and_wheel_fine_step(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-slider.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-slider.json")
    page.resize(1260, 830)
    page.show()
    player = _install_mock_player(page)
    _flush(qapp)

    try:
        # Every horizontal QSlider on LiveHubPage is upgraded to _LiveClickJumpSlider
        sliders = page.findChildren(QSlider)
        assert len(sliders) >= 1
        for sl in sliders:
            if sl.orientation() == Qt.Horizontal:
                assert isinstance(sl, _LiveClickJumpSlider)

        vol_slider = page.stage_vol_slider
        assert vol_slider.objectName() == "studioLiveStageVolSlider"
        vol_slider.setValue(10)
        _flush(qapp)
        assert vol_slider.value() == 10
        assert player.volume_val == 10

        # Left-clicking at 70% jumps directly to ~70% (NOT pageStep=10 -> 20!)
        w = max(60, vol_slider.width())
        h = max(12, vol_slider.height())
        click_70 = QPointF(w * 0.70, h * 0.5)
        press_ev = QMouseEvent(
            QEvent.MouseButtonPress, click_70, click_70, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier
        )
        release_ev = QMouseEvent(
            QEvent.MouseButtonRelease, click_70, click_70, Qt.LeftButton, Qt.NoButton, Qt.NoModifier
        )
        vol_slider.mousePressEvent(press_ev)
        vol_slider.mouseReleaseEvent(release_ev)
        _flush(qapp)

        assert 62 <= vol_slider.value() <= 78, f"Expected ~70% jump, got {vol_slider.value()}%"
        assert player.volume_val == vol_slider.value()
        assert page.stage_vol_lbl.text() == f"{vol_slider.value()}%"

        # Dragging smoothly tracks horizontal position to ~25%
        click_25 = QPointF(w * 0.25, h * 0.5)
        vol_slider.mousePressEvent(
            QMouseEvent(QEvent.MouseButtonPress, click_70, click_70, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        )
        vol_slider.mouseMoveEvent(
            QMouseEvent(QEvent.MouseMove, click_25, click_25, Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
        )
        vol_slider.mouseReleaseEvent(
            QMouseEvent(QEvent.MouseButtonRelease, click_25, click_25, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
        )
        _flush(qapp)
        assert 17 <= vol_slider.value() <= 33, f"Expected ~25% drag, got {vol_slider.value()}%"

        # Wheel fine-step (+2 / -2, and +1 with Shift)
        vol_slider.setValue(50)
        _flush(qapp)
        w_up = QWheelEvent(
            QPointF(w * 0.5, h * 0.5),
            QPointF(w * 0.5, h * 0.5),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        vol_slider.wheelEvent(w_up)
        assert vol_slider.value() == 52

        w_shift_up = QWheelEvent(
            QPointF(w * 0.5, h * 0.5),
            QPointF(w * 0.5, h * 0.5),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.NoButton,
            Qt.ShiftModifier,
            Qt.NoScrollPhase,
            False,
        )
        vol_slider.wheelEvent(w_shift_up)
        assert vol_slider.value() == 53

        w_down = QWheelEvent(
            QPointF(w * 0.5, h * 0.5),
            QPointF(w * 0.5, h * 0.5),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        vol_slider.wheelEvent(w_down)
        assert vol_slider.value() == 51
        assert player.volume_val == 51

        # Ctrl+Wheel on volume slider leaves volume untouched and bubbles to channel zapping
        ch1 = _make_channel("ch1", name="频道一")
        ch2 = _make_channel("ch2", name="频道二")
        page.set_channels((ch1, ch2))
        page.play_channel(ch1)
        _flush(qapp)
        w_ctrl = QWheelEvent(
            QPointF(w * 0.5, h * 0.5),
            QPointF(w * 0.5, h * 0.5),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.NoButton,
            Qt.ControlModifier,
            Qt.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(vol_slider, w_ctrl)
        _flush(qapp)
        assert vol_slider.value() == 51
        assert page._current_channel is ch2
    finally:
        page.shutdown()
        page.close()


def test_e15_left_column_removes_duplicate_play_stop_buttons_and_keeps_compat(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-left.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-left.json")
    page.resize(1260, 830)
    page.show()
    _install_mock_player(page)
    ch = _make_channel("cctv1", name="CCTV-1 综合")
    page.set_channels((ch,))
    _flush(qapp)

    try:
        # ZERO duplicate Play/Stop buttons inside the left channel-list column (_directory)
        left_buttons = page._directory.findChildren(QPushButton)
        left_labels = [btn.text().strip() for btn in left_buttons]
        assert "播放" not in left_labels, f"Duplicate Play button still in left column: {left_labels}"
        assert "停止" not in left_labels, f"Duplicate Stop button still in left column: {left_labels}"

        # Exactly ONE visible primary "播放" button across the entire page (right-stage stage_play_btn)
        visible_play_btns = [
            btn
            for btn in page.findChildren(QPushButton)
            if btn.isVisible() and btn.text().strip() == "播放"
        ]
        assert len(visible_play_btns) == 1
        assert visible_play_btns[0] is page.stage_play_btn

        # Calm left-column strategy summary strip updates cleanly with checkboxes
        assert page._left_strategy_summary_lbl.isVisible()
        assert "自动换台" in page._left_strategy_summary_lbl.text()
        assert "直连" in page._left_strategy_summary_lbl.text()

        page.auto_failover_check.setChecked(False)
        page.audio_only_check.setChecked(True)
        _flush(qapp)
        assert "手动换台" in page._left_strategy_summary_lbl.text()
        assert "仅音频" in page._left_strategy_summary_lbl.text()

        # Backward-compatible helpers & aliases still work
        assert page.play_btn.isEnabled()
        page.channel_list.setCurrentRow(0)
        page.play_selected()
        _flush(qapp)
        assert page._current_channel is not None and page._current_channel.key == "cctv1"
        page.stop_playback()
        _flush(qapp)
        assert page._current_channel is None
    finally:
        page.shutdown()
        page.close()


# ---------------------------------------------------------------------------
# 3. Backspace Stage / Fullscreen / YouTube Ping-Pong Recall + OSD + "回看" Pill (§6)
# ---------------------------------------------------------------------------


def test_e15_backspace_pingpong_stage_focus_fullscreen_and_recall_pill(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = LiveHealthStore(tmp_path / "health-recall.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-recall.json")
    page.resize(1260, 830)
    page.show()
    player = _install_mock_player(page)
    ch_a = _make_channel("ch-a", name="CCTV-1 综合")
    ch_b = _make_channel("ch-b", name="NHK World", country="日本")

    try:
        page.set_channels((ch_a, ch_b))
        _flush(qapp)

        # Compact "回看" pill sits on the right-stage control bar and starts disabled
        assert page.stage_recall_btn.isVisible()
        assert page.stage_recall_btn.text() == "回看"
        assert page.stage_recall_btn.parent() is page.stage_ctrl_bar
        assert page.stage_recall_btn.isEnabled() is False

        # Tune A -> B: _prev_channel records A and "回看" pill enables
        page.play_channel(ch_a)
        _flush(qapp)
        assert page._prev_channel is None
        assert page.stage_recall_btn.isEnabled() is False

        page.play_channel(ch_b)
        _flush(qapp)
        assert page._prev_channel is ch_a
        assert page._previous_played_channel is ch_a
        assert page.stage_recall_btn.isEnabled() is True

        # Focus on player._video_widget (video stage) -> Backspace MUST ping-pong B -> A!
        player._video_widget.setFocus()
        _flush(qapp)
        bs1 = QKeyEvent(QEvent.KeyPress, Qt.Key_Backspace, Qt.NoModifier)
        QApplication.sendEvent(player._video_widget, bs1)
        _flush(qapp)
        assert page._current_channel is ch_a
        assert page._prev_channel is ch_b
        assert page._stage_osd.isVisible() is True
        assert bool(page._stage_osd.windowFlags() & Qt.Tool)
        assert page._stage_osd.text() == "回看上一台：CCTV-1 综合"

        # Focus on player itself -> Backspace ping-pongs A -> B!
        player.setFocus()
        _flush(qapp)
        bs2 = QKeyEvent(QEvent.KeyPress, Qt.Key_Backspace, Qt.NoModifier)
        QApplication.sendEvent(player, bs2)
        _flush(qapp)
        assert page._current_channel is ch_b
        assert page._prev_channel is ch_a
        assert page._stage_osd.text() == "回看上一台：NHK World"

        # Fullscreen Backspace ping-pong keeps fullscreen active & pops OSD!
        page.toggle_fullscreen()
        _flush(qapp)
        assert page._fullscreen is True
        player._video_widget.setFocus()
        bs_fs = QKeyEvent(QEvent.KeyPress, Qt.Key_Backspace, Qt.NoModifier)
        QApplication.sendEvent(player._video_widget, bs_fs)
        _flush(qapp)
        assert page._fullscreen is True
        assert page._current_channel is ch_a
        assert page._stage_osd.isVisible() is True
        assert page._stage_osd.text() == "回看上一台：CCTV-1 综合"

        page.exit_fullscreen()
        _flush(qapp)

        # Clicking the right-stage "回看" pill also ping-pongs A -> B with OSD!
        page.stage_recall_btn.click()
        _flush(qapp)
        assert page._current_channel is ch_b
        assert page._prev_channel is ch_a
        assert page._stage_osd.text() == "回看上一台：NHK World"

        # Focusing search_edit + Backspace deletes text without switching channels!
        page.search_edit.setText("NHK")
        page.search_edit.setFocus()
        _flush(qapp)
        QTest.keyClick(page.search_edit, Qt.Key_Backspace)
        _flush(qapp)
        assert page.search_edit.text() == "NH"
        assert page._current_channel is ch_b
    finally:
        page.shutdown()
        page.close()


def test_e15_backspace_pingpong_across_youtube_live_transitions(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LiveHealthStore(tmp_path / "health-yt.json")
    page = LiveHubPage(_Host(), health_store=store, auto_probe=False, prefs_path=tmp_path / "prefs-yt.json")
    page.resize(1260, 830)
    page.show()
    _install_mock_player(page)

    ch_direct = _make_channel("direct-a", name="CCTV-4 中文国际")
    ch_yt1 = _make_channel(
        "yt-ann",
        name="ANN News Live",
        country="日本",
        url="https://www.youtube.com/@ANNnewsCH/live",
        source_type="youtube_live",
    )
    ch_yt2 = _make_channel(
        "yt-tokyo",
        name="Tokyo Shibuya Live",
        country="日本",
        url="https://www.youtube.com/watch?v=SHIBUYA1234",
        source_type="youtube_live",
    )

    def _fake_resolve(url: str, **_kwargs):
        vid = "ANN00000001" if "ANNnewsCH" in url else "SHIBUYA1234"
        return YouTubeLiveResolveResult(
            ok=True,
            hls_url=f"https://manifest.googlevideo.com/api/manifest/hls_variant/id/{vid}/index.m3u8",
            video_id=vid,
            is_live=True,
        )

    monkeypatch.setattr("cozone.gui.studio.page_live.resolve_youtube_live_hls", _fake_resolve)

    try:
        page.set_channels((ch_direct, ch_yt1, ch_yt2))
        _flush(qapp)

        # 1) Direct -> YouTube: _prev_channel MUST record Direct A cleanly!
        page.play_channel(ch_direct)
        _flush(qapp)
        page.play_channel(ch_yt1)
        assert page._prev_channel is ch_direct
        _wait_until(qapp, lambda: not page._is_resolving_youtube and page._current_channel is not None and page._current_channel.source_type == "hls")
        assert page._current_channel.key == "yt-ann"
        assert page._prev_channel is ch_direct

        # 2) Backspace from YouTube -> recalls Direct A and stores original youtube_live B!
        page.stage.setFocus()
        QApplication.sendEvent(page.stage, QKeyEvent(QEvent.KeyPress, Qt.Key_Backspace, Qt.NoModifier))
        _flush(qapp)
        assert page._current_channel is ch_direct
        assert page._prev_channel is ch_yt1
        assert page._prev_channel.source_type == "youtube_live"
        assert page._stage_osd.text() == "回看上一台：CCTV-4 中文国际"

        # 3) Backspace from Direct A -> recalls YouTube B and stores Direct A!
        QApplication.sendEvent(page.stage, QKeyEvent(QEvent.KeyPress, Qt.Key_Backspace, Qt.NoModifier))
        assert page._prev_channel is ch_direct
        assert page._stage_osd.text() == "回看上一台：ANN News Live"
        _wait_until(qapp, lambda: not page._is_resolving_youtube and page._current_channel.key == "yt-ann")
        assert page._prev_channel is ch_direct

        # 4) YouTube B -> YouTube C -> Backspace ping-pongs YouTube C <-> YouTube B!
        page.play_channel(ch_yt2)
        assert page._prev_channel is ch_yt1
        _wait_until(qapp, lambda: not page._is_resolving_youtube and page._current_channel.key == "yt-tokyo")
        assert page._prev_channel is ch_yt1

        page.stage_recall_btn.click()
        assert page._prev_channel is ch_yt2
        assert page._stage_osd.text() == "回看上一台：ANN News Live"
        _wait_until(qapp, lambda: not page._is_resolving_youtube and page._current_channel.key == "yt-ann")
    finally:
        page.shutdown()
        page.close()


def test_e15_real_cinema_player_backspace_and_fullscreen_epg_sync(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Backspace recall and fullscreen EPG mini-bar work with the real CinemaPlayerWidget."""
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    now = time.time()
    epg_svc = LiveEpgService(cache_path=tmp_path / "epg-real.json", logo_dir=tmp_path / "logos-real")
    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="c1"><display-name>CCTV-1 综合</display-name></channel>'
        '<channel id="c2"><display-name>NHK World</display-name></channel>'
        f'<programme start="{_fmt_utc(now - 900)}" stop="{_fmt_utc(now + 900)}" channel="c1">'
        "<title>新闻联播</title></programme>"
        f'<programme start="{_fmt_utc(now - 600)}" stop="{_fmt_utc(now + 1200)}" channel="c2">'
        "<title>NHK Newsline</title></programme>"
        "</tv>"
    ).encode("utf-8")
    epg_svc.ingest_xmltv_bytes(xml_bytes, feed_key="e15-real", now_ts=now)

    store = LiveHealthStore(tmp_path / "health-real.json")
    page = LiveHubPage(
        _Host(str(tmp_path)),
        health_store=store,
        epg_service=epg_svc,
        auto_probe=False,
        prefs_path=tmp_path / "prefs-real.json",
    )
    page.resize(1260, 830)
    page.show()
    player = page._ensure_player()
    assert isinstance(player, CinemaPlayerWidget)

    class _FakeMP:
        def __init__(self) -> None:
            self.playbackStateChanged = _SignalStub()
            self.errorOccurred = _SignalStub()

        def stop(self) -> None:
            pass

        def setSource(self, _qurl) -> None:  # noqa: N802
            pass

        def play(self) -> None:
            pass

        def hasVideo(self) -> bool:  # noqa: N802
            return False

        def position(self) -> int:
            return 0

    fake_mp = _FakeMP()
    monkeypatch.setattr(player, "_ensure_player", lambda: fake_mp)
    monkeypatch.setattr(player._proxy, "register_stream", lambda url, **_kw: f"http://127.0.0.1:18080/live.m3u8?u={url}")
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_k: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_k: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_k: None)

    ch1 = _make_channel("c1", name="CCTV-1 综合")
    ch2 = _make_channel("c2", name="NHK World", country="日本")

    try:
        page.set_channels((ch1, ch2))
        page.play_channel(ch1)
        page.play_channel(ch2)
        _flush(qapp)

        assert page._current_channel is ch2
        assert page._prev_channel is ch1

        # Enter fullscreen on real CinemaPlayerWidget -> EPG mini-bar syncs with _top_bar
        player.toggle_fullscreen()
        _flush(qapp)
        assert page._fullscreen is True
        assert player._top_bar.isVisible() is True
        assert page._fs_epg_bar.isVisible() is True
        assert "NHK Newsline" in page._fs_epg_title_lbl.text()

        # Backspace while focus is on real CinemaPlayerWidget._stage_stack recalls ch1 in fullscreen!
        player._stage_stack.setFocus()
        _flush(qapp)
        QApplication.sendEvent(player._stage_stack, QKeyEvent(QEvent.KeyPress, Qt.Key_Backspace, Qt.NoModifier))
        _flush(qapp)
        assert page._fullscreen is True
        assert page._current_channel is ch1
        assert page._prev_channel is ch2
        assert page._stage_osd.text() == "回看上一台：CCTV-1 综合"
        assert "新闻联播" in page._fs_epg_title_lbl.text()

        # Auto-hiding _top_bar hides _fs_epg_bar cleanly
        player._top_bar.hide()
        _flush(qapp)
        assert page._fs_epg_bar.isVisible() is False

        page.exit_fullscreen()
        _flush(qapp)
        assert page._fullscreen is False
        assert page._fs_epg_bar.isVisible() is False
    finally:
        page.shutdown()
        page.close()
        epg_svc.shutdown()


# ---------------------------------------------------------------------------
# 4. Visible-Only 15s EPG Progress Ticker, Top-of-Hour Rollover & Fullscreen EPG Mini-Bar (§6)
# ---------------------------------------------------------------------------


def test_e15_visible_only_15s_epg_ticker_rollover_minimize_and_fullscreen_minibar(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Base clock aligned to an exact top-of-hour boundary: 18:00:00 UTC
    hour_18 = 1_800_000_000.0 - (1_800_000_000.0 % 3600.0)
    hour_19 = hour_18 + 3600.0
    hour_20 = hour_19 + 3600.0
    hour_21 = hour_20 + 3600.0
    clock = [hour_18 + 45 * 60.0]  # 18:45:00 -> 15 min remaining

    epg_svc = LiveEpgService(cache_path=tmp_path / "epg-tick.json", logo_dir=tmp_path / "logos-tick")
    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="cctv1"><display-name>CCTV-1 综合</display-name></channel>'
        f'<programme start="{_fmt_utc(hour_18)}" stop="{_fmt_utc(hour_19)}" channel="cctv1">'
        "<title>晚间新闻联播</title></programme>"
        f'<programme start="{_fmt_utc(hour_19)}" stop="{_fmt_utc(hour_20)}" channel="cctv1">'
        "<title>焦点访谈</title></programme>"
        f'<programme start="{_fmt_utc(hour_20)}" stop="{_fmt_utc(hour_21)}" channel="cctv1">'
        "<title>深夜影院</title></programme>"
        "</tv>"
    ).encode("utf-8")
    epg_svc.ingest_xmltv_bytes(xml_bytes, feed_key="e15", now_ts=clock[0])

    store = LiveHealthStore(tmp_path / "health-epg.json")
    host_win = QMainWindow()
    page = LiveHubPage(
        _Host(),
        parent=host_win,
        health_store=store,
        epg_service=epg_svc,
        auto_probe=False,
        prefs_path=tmp_path / "prefs-epg.json",
    )
    host_win.setCentralWidget(page)
    host_win.resize(1260, 830)
    monkeypatch.setattr(page, "_now", lambda: clock[0])

    player = _install_mock_player(page, with_top_bar=True)
    ch = _make_channel("cctv1", name="CCTV-1 综合")

    try:
        # Before show(): _epg_tick_timer MUST NOT run (0% background CPU)
        assert page._epg_tick_timer.interval() == EPG_TICK_INTERVAL_MS == 15_000
        assert page._epg_tick_timer.isActive() is False

        host_win.show()
        page.set_channels((ch,))
        page.play_channel(ch)
        _flush(qapp)

        # Visible -> _epg_tick_timer runs & displays real-time remaining minutes
        assert page._epg_tick_timer.isActive() is True
        assert "晚间新闻联播" in page.epg_now_lbl.text()
        assert "剩余 15 分钟" in page.epg_now_lbl.text()
        assert "焦点访谈" in page.epg_next_lbl.text()
        assert page.epg_progress_bar._progress == pytest.approx(0.75, abs=0.01)
        assert page._fs_epg_bar.isVisible() is False

        # Enter fullscreen -> top-level Qt.Tool fullscreen EPG mini-bar displays title + progress bar
        page.toggle_fullscreen()
        _flush(qapp)
        assert page._fullscreen is True
        assert bool(page._fs_epg_bar.windowFlags() & Qt.Tool)
        assert page._fs_epg_bar.isVisible() is True
        assert "晚间新闻联播" in page._fs_epg_title_lbl.text()
        assert "剩余 15 分钟" in page._fs_epg_title_lbl.text()
        assert page._fs_epg_progress_bar._progress == pytest.approx(0.75, abs=0.01)

        # 10 minutes later (18:55) -> ticker updates remaining minutes to 5 min in real time
        clock[0] = hour_18 + 55 * 60.0
        page._on_epg_tick()
        _flush(qapp)
        assert "剩余 5 分钟" in page.epg_now_lbl.text()
        assert "剩余 5 分钟" in page._fs_epg_title_lbl.text()
        assert page._fs_epg_progress_bar._progress == pytest.approx(55.0 / 60.0, abs=0.01)

        # Cross top-of-hour boundary (19:01) -> automatic rollover to "焦点访谈" + next "深夜影院"
        clock[0] = hour_19 + 60.0
        page._on_epg_tick()
        _flush(qapp)
        assert "焦点访谈" in page.epg_now_lbl.text()
        assert "剩余 59 分钟" in page.epg_now_lbl.text()
        assert "深夜影院" in page.epg_next_lbl.text()
        assert "焦点访谈" in page._fs_epg_title_lbl.text()
        assert "剩余 59 分钟" in page._fs_epg_title_lbl.text()
        assert page._fs_epg_progress_bar._progress == pytest.approx(1.0 / 60.0, abs=0.01)
        row0 = page.channel_list.channel_model.row_at(0)
        assert row0 is not None and row0.epg_now == "焦点访谈"

        # Hiding player._top_bar auto-hides fullscreen EPG mini-bar; showing brings it back
        player._top_bar.hide()
        _flush(qapp)
        assert page._fs_epg_bar.isVisible() is False
        player._top_bar.show()
        _flush(qapp)
        assert page._fs_epg_bar.isVisible() is True

        # Exit fullscreen -> fullscreen EPG mini-bar hides cleanly
        page.exit_fullscreen()
        _flush(qapp)
        assert page._fs_epg_bar.isVisible() is False

        # Minimizing parent window immediately stops _epg_tick_timer (0% background CPU)
        host_win.setWindowState(Qt.WindowMinimized)
        _flush(qapp)
        assert page._epg_tick_timer.isActive() is False

        # Restoring parent window immediately restarts _epg_tick_timer & refreshes remaining minutes
        clock[0] = hour_19 + 15 * 60.0
        host_win.setWindowState(Qt.WindowNoState)
        _flush(qapp)
        assert page._epg_tick_timer.isActive() is True
        assert "剩余 45 分钟" in page.epg_now_lbl.text()

        # hideEvent immediately stops _epg_tick_timer -> 0 background ticks while hidden
        tick_hits: list[int] = []
        page._epg_tick_timer.timeout.connect(lambda: tick_hits.append(1))
        page._epg_tick_timer.setInterval(25)
        page.hide()
        _flush(qapp)
        assert page._epg_tick_timer.isActive() is False
        QTest.qWait(90)
        _flush(qapp)
        assert tick_hits == []

        # showEvent restarts _epg_tick_timer AND refreshes immediately
        clock[0] = hour_19 + 30 * 60.0
        page._epg_tick_timer.setInterval(EPG_TICK_INTERVAL_MS)
        page.show()
        _flush(qapp)
        assert page._epg_tick_timer.isActive() is True
        assert "剩余 30 分钟" in page.epg_now_lbl.text()
    finally:
        page.shutdown()
        host_win.close()
        epg_svc.shutdown()


# ---------------------------------------------------------------------------
# 5. Dual-Theme WCAG >= 4.5:1 Contrast & 150%/200% DPI Zero-Clipping Verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", ("obsidian", "alabaster"))
def test_e15_dual_theme_wcag_contrast_and_dpi_zero_clipping(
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
    epg_svc.ingest_xmltv_bytes(xml_bytes, feed_key="e15-ui", now_ts=now)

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
    )
    store.record_probe("cctv1", status=LiveHealthStatus.VERIFIED, latency_ms=54, resolution="3840x2160", codec="h265", bitrate=12_000_000, tested_at=now)
    store.toggle_favorite("cctv1")

    page = None
    try:
        studio_theme.apply(theme_name, app=qapp)
        _flush(qapp)

        # WCAG >= 4.5:1 checks on E15 surfaces (stage_recall_btn, _stage_osd, _fs_epg_bar, strategy summary)
        assert contrast_ratio(studio_theme.color("text"), studio_theme.color("card2")) >= 4.5
        assert contrast_ratio(studio_theme.color("text"), studio_theme.color("surface3")) >= 4.5
        assert contrast_ratio(studio_theme.color("muted"), studio_theme.color("surface")) >= 4.5
        assert contrast_ratio(studio_theme.color("accent"), studio_theme.color("surface3")) >= 4.5

        page = LiveHubPage(
            _Host(),
            health_store=store,
            epg_service=epg_svc,
            auto_probe=False,
            prefs_path=tmp_path / f"prefs-{theme_name}.json",
        )
        _install_mock_player(page)
        page.resize(1260, 830)
        page.show()
        page.set_channels(channels, "已加载 2 个频道")
        page.play_channel(channels[1])
        page.play_channel(channels[0])
        _flush(qapp, ticks=5)

        assert page.stage_recall_btn.isEnabled() is True
        assert page.stage_ctrl_bar.isVisible() is True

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
            assert clips == [], f"{theme_name} {int(scale * 100)}% DPI clipping: {clips}"
    finally:
        if page is not None:
            page.shutdown()
            page.close()
        qapp.setFont(orig_font)
        qapp.setStyleSheet(orig_qss)
        studio_theme.apply(orig_theme, app=qapp)
        epg_svc.shutdown()

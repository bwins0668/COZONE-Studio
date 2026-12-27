"""COZONE Studio v1.4.0 D03: CinemaPlayerWindow single-header hierarchy, key forwarding,
async coalesced progress writer deduplication, moveEvent overlay sync & MiniPiPWindow transform sync.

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
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QImage, QKeyEvent, QLinearGradient, QMoveEvent, QPainter, QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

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


def _wait_until(app: QApplication, predicate, timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert predicate()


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
        self.pos = 120_000
        self.dur = 3_600_000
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


def _sample_item(*, key: str = "d03-item|2026", title: str = "星海航道") -> CinemaItem:
    eps = tuple(
        PlayEpisode(f"第{i:02d}集", f"https://cdn.example.invalid/d03/ep{i}.m3u8", i - 1)
        for i in range(1, 5)
    )
    routes = (
        PlayRoute("主线", "src_main", "主源", eps, quality="1080P", latency_ms=95),
        PlayRoute("备线", "src_bak", "备源", eps, quality="1080P", latency_ms=130),
    )
    return CinemaItem(
        key=key,
        title=title,
        source_id="src_main",
        source_name="主源",
        vod_id="14003",
        year="2026",
        category="科幻",
        remarks="4集全 · 1080P",
        routes=routes,
    )


def _install_fake_player(player, monkeypatch: pytest.MonkeyPatch) -> _FakeMediaPlayer:
    mp = _FakeMediaPlayer(player)
    player._mp = mp
    seq = [0]

    def _fake_reg(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49991/stream/d03_{seq[0]}/index.m3u8?src={url}"

    monkeypatch.setattr(player._proxy, "register_stream", _fake_reg)
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)
    return mp


def _make_frame_image(width: int, height: int, left_rgb: tuple[int, int, int], right_rgb: tuple[int, int, int]) -> QImage:
    """Create a distinctive two-tone frame so rotation and horizontal mirroring are pixel-verifiable."""
    img = QImage(width, height, QImage.Format_ARGB32)
    img.fill(QColor(*left_rgb))
    p = QPainter(img)
    p.fillRect(width // 2, 0, width - width // 2, height, QColor(*right_rgb))
    p.end()
    return img


class _FakeVideoFrame:
    def __init__(self, img: QImage) -> None:
        self._img = img

    def isValid(self) -> bool:  # noqa: N802
        return not self._img.isNull()

    def toImage(self) -> QImage:  # noqa: N802
        return self._img


class _FakeVideoSink(QObject):
    videoFrameChanged = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._last_frame = _FakeVideoFrame(QImage())

    def emit_frame(self, img: QImage) -> None:
        self._last_frame = _FakeVideoFrame(img)
        self.videoFrameChanged.emit(self._last_frame)

    def videoFrame(self):  # noqa: N802
        return self._last_frame


# ==============================================================================
# 1. Single-Header Chrome (No Duplicate Top Bar) + Vertical Viewport Height Gain
# ==============================================================================
def test_single_header_chrome_eliminates_duplicate_top_bar_and_reclaims_viewport_height(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    try:
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        # Windowed mode: ONLY _watch_hdr is shown; embedded player._top_bar is hidden and inner margins collapsed!
        assert win._watch_hdr.isVisible() is True
        assert win.player._top_bar.isVisible() is False
        assert win.player.top_back_btn.isVisible() is False
        margins = win.player._root_lay.contentsMargins()
        assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (0, 0, 0, 0)

        stage_h_single = win.player._stage_stack.height()
        assert stage_h_single >= 680

        # Trying to re-show player._top_bar in windowed mode (e.g. via set_fullscreen_state(False)) is suppressed!
        win.player.set_fullscreen_state(False)
        qapp.processEvents()
        assert win._watch_hdr.isVisible() is True
        assert win.player._top_bar.isVisible() is False
        margins_after = win.player._root_lay.contentsMargins()
        assert (margins_after.left(), margins_after.top(), margins_after.right(), margins_after.bottom()) == (0, 0, 0, 0)

        # Fullscreen mode: _watch_hdr hides cleanly and embedded player._top_bar works as fullscreen hover bar
        win.player.toggle_fullscreen()
        qapp.processEvents()
        assert win._fullscreen is True
        assert win._watch_hdr.isHidden() is True
        assert win.player._top_bar.isHidden() is False

        # Exiting fullscreen restores single-header chrome (no double titlebar!)
        win.player.exit_fullscreen()
        qapp.processEvents()
        assert win._fullscreen is False
        assert win._watch_hdr.isHidden() is False
        assert win.player._top_bar.isHidden() is True
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. Header Button Hierarchy (Primary Drawer Toggle vs Ghost Search 4K) & WCAG
# ==============================================================================
def test_header_button_hierarchy_elevates_drawer_and_demotes_search_4k_with_wcag_contrast(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    try:
        assert win.drawer_toggle_btn.text() == "选集 / 线路"
        assert win.drawer_toggle_btn.property("tier") == "primary"
        assert win.drawer_toggle_btn.property("pill") is True
        assert win.drawer_toggle_btn.toolTip() == "打开选集与线路面板"

        assert win.search_4k_btn.text() == "搜 4K 原盘"
        assert win.search_4k_btn.property("tier") == "ghost"
        assert win.search_4k_btn.property("pill") is True

        assert win.watchlist_btn.property("tier") != "primary"
        assert win.watchlist_btn.property("pill") is True

        # Visual hierarchy order: drawer_toggle_btn sits ahead of demoted search_4k_btn
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()
        assert win.drawer_toggle_btn.geometry().right() < win.search_4k_btn.geometry().left()

        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp)
            qapp.setPalette(build_studio_palette(th, accent_key=studio_theme.accent_key))
            win.apply_theme()
            qapp.processEvents()

            t = studio_theme.token
            # Elevated primary button contrast (unchecked: accent_fg on accent; checked: accent on accent_bg)
            assert _wcag_contrast(t("accent_fg"), t("accent")) >= 4.5, th
            assert _wcag_contrast(t("accent"), t("accent_bg")) >= 4.5, th
            # Demoted ghost search_4k_btn & secondary watchlist_btn contrast on header background
            assert _wcag_contrast(t("muted"), t("bg")) >= 4.5, th
            assert _wcag_contrast(t("text"), t("hover")) >= 4.5, th

            # Toggle drawer open & closed cleanly updates icons & checked styling
            win.set_drawer_open(True)
            qapp.processEvents()
            assert win.drawer_toggle_btn.isChecked() is True
            assert not win.drawer_toggle_btn.icon().isNull()

            win.set_drawer_open(False)
            qapp.processEvents()
            assert win.drawer_toggle_btn.isChecked() is False
            assert not win.drawer_toggle_btn.icon().isNull()
    finally:
        win.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)


# ==============================================================================
# 3. Key Forwarding (M, B, X, C, Z, ,, ., [, ]) & Text-Entry Safety
# ==============================================================================
def test_window_key_forwarding_m_b_x_c_z_comma_period_brackets_and_text_entry_safety(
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
    filter_edit = QLineEdit(win._watch_side)
    win._watch_side.body_layout().addWidget(filter_edit)

    try:
        win.resize(1260, 830)
        win.show()
        item = _sample_item()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(3_600_000)
        mp.pos = 180_000
        player._on_pos(180_000)
        win.set_drawer_open(True)
        qapp.processEvents()

        # Verify ALL 9 keys when focus sits on a header button AND on a drawer sibling button!
        for target_btn in (win.drawer_toggle_btn, ep_btn):
            target_btn.setFocus()
            qapp.processEvents()

            # B -> adds bookmark at distinct timestamp
            mp.pos = 180_000 + (5_000 if target_btn is ep_btn else 0)
            bm_before = len(player.list_bookmarks())
            QTest.keyClick(target_btn, Qt.Key_B)
            qapp.processEvents()
            assert len(player.list_bookmarks()) == bm_before + 1

            # M -> forwarded cleanly to embedded player (_on_m_hotkey: bookmark in VOD / mute in Live)
            m_calls: list[int] = []
            orig_m = player._on_m_hotkey
            monkeypatch.setattr(player, "_on_m_hotkey", lambda: m_calls.append(1))
            QTest.keyClick(target_btn, Qt.Key_M)
            qapp.processEvents()
            assert len(m_calls) == 1
            monkeypatch.setattr(player, "_on_m_hotkey", orig_m)

            # C -> faster/cycle speed, X -> slower speed, Z -> reset 1.0x
            player._rate_idx = 2  # 1.0x
            QTest.keyClick(target_btn, Qt.Key_C)
            qapp.processEvents()
            assert player._rate_idx == 3  # 1.25x

            QTest.keyClick(target_btn, Qt.Key_X)
            qapp.processEvents()
            assert player._rate_idx == 2  # 1.0x

            player._rate_idx = 4  # 1.5x
            QTest.keyClick(target_btn, Qt.Key_Z)
            qapp.processEvents()
            assert player._rate_idx == 2 and player._RATES[player._rate_idx] == pytest.approx(1.0)

            # , / . -> frame step backward / forward
            steps: list[int] = []
            orig_step = player.step_frame
            monkeypatch.setattr(player, "step_frame", lambda d=1: (steps.append(int(d)), mp.pos)[1])
            QTest.keyClick(target_btn, Qt.Key_Comma)
            QTest.keyClick(target_btn, Qt.Key_Period)
            qapp.processEvents()
            assert steps == [-1, 1]
            monkeypatch.setattr(player, "step_frame", orig_step)

            # [ / ] -> fine subtitle offset -100ms / +100ms (EXACTLY ONCE per keypress, never doubled by QShortcut!)
            player._sub_offset_ms = 0
            QTest.keyClick(target_btn, Qt.Key_BracketLeft)
            qapp.processEvents()
            assert player._sub_offset_ms == -100
            QTest.keyClick(target_btn, Qt.Key_BracketRight)
            qapp.processEvents()
            assert player._sub_offset_ms == 0

        # Delegation priority: if CinemaPlayerWidget._handle_player_key_press consumes the key (Wave 2 D02),
        # CinemaPlayerWindow does NOT double-run fallback handlers!
        delegated_keys: list[int] = []

        def _spy_player_key(ev, *, target_obj=None) -> bool:
            delegated_keys.append(int(ev.key()))
            ev.accept()
            return True

        monkeypatch.setattr(player, "_handle_player_key_press", _spy_player_key)
        for k in (
            Qt.Key_M,
            Qt.Key_B,
            Qt.Key_X,
            Qt.Key_C,
            Qt.Key_Z,
            Qt.Key_Comma,
            Qt.Key_Period,
            Qt.Key_BracketLeft,
            Qt.Key_BracketRight,
        ):
            ev = QKeyEvent(QEvent.KeyPress, k, Qt.NoModifier)
            assert win._handle_window_key_press(ev, target_obj=ep_btn) is True
        assert len(delegated_keys) == 9

        # Text-entry safety: QLineEdit is NOT hijacked by any forwarded hotkey!
        filter_edit.setFocus()
        qapp.processEvents()
        delegated_keys.clear()
        for k in (Qt.Key_M, Qt.Key_B, Qt.Key_X, Qt.Key_C, Qt.Key_Z, Qt.Key_Comma, Qt.Key_Period, Qt.Key_BracketLeft, Qt.Key_BracketRight):
            QTest.keyClick(filter_edit, k)
        qapp.processEvents()
        assert delegated_keys == []
        assert filter_edit.text().lower() == "mbxcz,.[]"
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. moveEvent Immediate Floating Subtitle & OSD Overlay Synchronization
# ==============================================================================
def test_move_event_immediately_syncs_floating_subtitle_and_osd_overlays(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    try:
        win.resize(1180, 720)
        win.show()
        qapp.processEvents()

        # Mount active external subtitle & flash active OSD
        track = SubtitleTrack([SubtitleCue(0, 60_000, "跨屏拖动同步字幕")], source_name="sync.srt")
        player.set_subtitle_track(track, "sync.srt")
        player._subtitle_overlay.setText("跨屏拖动同步字幕")
        player._subtitle_overlay.adjustSize()
        player.show_osd("倍速：1.5x", duration_ms=5000)
        qapp.processEvents()

        sub = player._subtitle_overlay
        osd = player._osd
        anchor = player._stage_stack

        # Drag across two monitor coordinates (primary & simulated secondary right monitor)
        for target_pt in (QPoint(40, 30), QPoint(1480, 220), QPoint(-640, 120)):
            old_pt = win.pos()
            win.move(target_pt)
            QApplication.sendEvent(win, QMoveEvent(win.pos(), old_pt))
            qapp.processEvents()

            expected_sub_anchor = anchor.mapToGlobal(QPoint(anchor.width() // 2, max(16, anchor.height() - 28)))
            expected_sub_pos = QPoint(expected_sub_anchor.x() - sub.width() // 2, expected_sub_anchor.y() - sub.height())
            expected_osd_anchor = anchor.mapToGlobal(QPoint(anchor.width() // 2, 26))
            expected_osd_pos = QPoint(expected_osd_anchor.x() - osd.width() // 2, expected_osd_anchor.y())

            assert sub.pos() == expected_sub_pos
            assert osd.pos() == expected_osd_pos
            # Must NEVER pop floating Tool windows in offscreen mode!
            assert sub.isVisible() is False
            assert osd.isVisible() is False
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 5. Coalesced Async Single-Thread Progress Writer & CinemaHubPage Deduplication
# ==============================================================================
def test_async_coalesced_progress_writer_offloads_ui_thread_and_dedups_against_cinema_hub(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import page_cinema as pc_mod
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow
    from cozone.gui.studio.page_cinema import CinemaHubPage

    # Part A: Standalone CinemaPlayerWindow offloads periodic 5s snapshots to a single coalesced background thread
    state_dir = tmp_path / "async_standalone"
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=state_dir)
    mp = _install_fake_player(win.player, monkeypatch)
    item = _sample_item(key="d03-async|2026", title="异步进度测试")

    ui_tid = threading.get_ident()
    recorded_calls: list[tuple[int, int]] = []
    first_entered = threading.Event()
    release_first = threading.Event()
    orig_record = CinemaStore.record_progress

    def _spy_record(self_store, rec_item, **kwargs):
        tid = threading.get_ident()
        pos_ms = int(kwargs["position_ms"])
        recorded_calls.append((tid, pos_ms))
        if len(recorded_calls) == 1:
            first_entered.set()
            release_first.wait(timeout=2.0)
        return orig_record(self_store, rec_item, **kwargs)

    monkeypatch.setattr(CinemaStore, "record_progress", _spy_record)

    try:
        assert win._has_external_progress_owner() is False
        assert win.player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        win.player._save_timer.stop()
        mp.dur = 3_600_000
        win.player._on_dur(3_600_000)

        # Trigger initial tick -> blocks background writer inside first write while UI thread stays non-blocking!
        mp.pos = 10_000
        t0 = time.monotonic()
        win.player._emit_progress()
        assert first_entered.wait(timeout=2.0)

        # Emit 14 rapid periodic snapshots while writer thread is busy -> must return immediately & coalesce!
        for step in range(2, 16):
            mp.pos = step * 10_000
            win.player._emit_progress()
        ui_elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert ui_elapsed_ms < 400.0, f"UI thread blocked for {ui_elapsed_ms:.1f}ms during async progress enqueue"

        release_first.set()
        assert win._progress_writer.flush_sync(timeout=3.0) is True

        # Every SQLite write happened on a SINGLE non-UI background thread and coalesced (< 15 writes)!
        assert recorded_calls
        tids = {tid for tid, _pos in recorded_calls}
        assert ui_tid not in tids
        assert len(tids) == 1
        assert len(recorded_calls) <= 3  # 15 burst ticks coalesced to <= 3 SQLite writes!
        assert recorded_calls[-1][1] == 150_000

        # Re-emitting identical unchanged position -> deduplicated in memory (0 extra SQLite writes!)
        count_before_dup = len(recorded_calls)
        win.player._emit_progress()
        assert win._progress_writer.flush_sync(timeout=1.0) is True
        assert len(recorded_calls) == count_before_dup

        # Persisted DB holds exact final coalesced position
        verify_store = CinemaStore(state_dir)
        try:
            saved = verify_store.get_progress(item.key)
            assert saved is not None
            assert saved.position_ms == 150_000
        finally:
            verify_store.close()
    finally:
        release_first.set()
        win.shutdown()
        assert win._progress_writer.is_running is False
        _flush_qt(qapp)

    # Part B: Owned by CinemaHubPage -> CinemaPlayerWindow deduplicates completely (0 duplicate _progress_store writes!)
    monkeypatch.setattr(CinemaStore, "record_progress", orig_record)
    monkeypatch.setattr(pc_mod, "verify_stream_url", lambda *_a, **_kw: True)
    page = CinemaHubPage(host)
    page._init_load_timer.stop()
    monkeypatch.setattr(page, "_hydrate_full_routes_async", lambda _it: None)
    monkeypatch.setattr(page, "_cross_match_current", lambda **_kw: None)
    monkeypatch.setattr(page, "_enrich_watch_meta_async", lambda _it: None)
    mp_hub = _install_fake_player(page.player, monkeypatch)

    try:
        hub_item = _sample_item(key="d03-hub-dedup|2026", title="去重写入测试")
        page.open_item(hub_item, auto_play=True)
        _wait_until(qapp, lambda: page.player._cur_item is not None and page.player._cur_item.key == hub_item.key)
        page.player._save_timer.stop()
        mp_hub.dur = 2_400_000
        page.player._on_dur(2_400_000)

        pwin = page._player_win
        assert pwin._has_external_progress_owner() is True

        # Periodic 5s tick & close flush must NEVER open pwin._progress_store or duplicate writes!
        mp_hub.pos = 123_450
        page.player._emit_progress()
        qapp.processEvents()
        mp_hub.pos = 234_560
        pwin.close()
        qapp.processEvents()

        assert pwin._progress_store is None
        assert pwin._progress_writer.writes_completed == 0
        assert pwin._progress_writer.is_running is False
        saved_hub = page._store.get_progress(hub_item.key)
        assert saved_hub is not None
        assert saved_hub.position_ms == 234_560
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 6. MiniPiPWindow Transform Sync (Rotate / Mirror Never Freezes on Stale Frame)
# ==============================================================================
def test_pip_window_subscribes_frame_transform_rebinds_sink_and_renders_rotated_mirrored_frames(
    qapp: QApplication,
) -> None:
    from cozone.gui.studio.pip_window import MiniPiPWindow

    class _FakeTransform(QObject):
        transform_changed = Signal(int, bool)

        def __init__(self, swap_cb, parent: QObject | None = None) -> None:
            super().__init__(parent)
            self._swap_cb = swap_cb
            self._rotation = 0
            self._mirrored = False

        @property
        def rotation(self) -> int:
            return self._rotation

        @property
        def mirrored(self) -> bool:
            return self._mirrored

        def rotate(self) -> int:
            self._rotation = (self._rotation + 90) % 360
            self._swap_cb(bool(self._rotation or self._mirrored))
            self.transform_changed.emit(self._rotation, self._mirrored)
            return self._rotation

        def toggle_mirror(self) -> bool:
            self._mirrored = not self._mirrored
            self._swap_cb(bool(self._rotation or self._mirrored))
            self.transform_changed.emit(self._rotation, self._mirrored)
            return self._mirrored

        def reset(self) -> None:
            self._rotation = 0
            self._mirrored = False
            self._swap_cb(False)
            self.transform_changed.emit(0, False)

    class _DummyTransformPlayer(QWidget):
        playback_generation_changed = Signal(int)

        def __init__(self) -> None:
            super().__init__()
            self.now_lbl = QLabel("小窗旋转测试", self)
            self._mp = _FakeMediaPlayer(self)
            self.sink_widget = _FakeVideoSink(self)
            self.sink_transform = _FakeVideoSink(self)
            self._active_sink = self.sink_widget
            self._frame_transform = _FakeTransform(self._on_swap, self)

        def _on_swap(self, transform_active: bool) -> None:
            self._active_sink = self.sink_transform if transform_active else self.sink_widget

        def is_playing(self) -> bool:
            return True

        def video_sink(self):
            return self._active_sink

    player = _DummyTransformPlayer()
    pip = MiniPiPWindow(None)
    pip.set_frame_cap(60)
    try:
        pip.attach("cinema", player, "小窗旋转测试")
        assert pip._sink is player.sink_widget
        assert pip._get_transform_owner() is player._frame_transform

        # Frame 1 on initial widget sink (landscape 160x90: red left, blue right)
        f1 = _make_frame_image(160, 90, (220, 40, 40), (40, 80, 220))
        player.sink_widget.emit_frame(f1)
        assert pip._display_frame_image().size() == QSize(160, 90)

        # Rotate 90° -> FrameTransform swaps mp.videoSink() to sink_transform -> PiP IMMEDIATELY rebinds!
        player._frame_transform.rotate()
        assert pip._sink is player.sink_transform
        assert pip._transform_rotation == 90
        assert pip._display_frame_image().size() == QSize(90, 160)

        # New frame 2 arrives on sink_transform -> PiP MUST update (never frozen on frame 1!)
        f2 = _make_frame_image(160, 90, (30, 200, 90), (230, 190, 30))
        player.sink_transform.emit_frame(f2)
        disp2 = pip._display_frame_image()
        assert disp2.size() == QSize(90, 160)
        # Verify green top half after 90° CW rotation of (left=green, right=yellow)
        top_px = disp2.pixelColor(45, 20)
        bot_px = disp2.pixelColor(45, 140)
        assert top_px.green() > 160 and bot_px.red() > 180

        # Old sink_widget MUST be disconnected so stale emissions cannot corrupt live frame
        player.sink_widget.emit_frame(f1)
        assert pip._frame_img is f2

        # Mirror toggle -> horizontal mirror flips left/right cleanly
        player._frame_transform.reset()
        assert pip._sink is player.sink_widget
        assert pip._transform_rotation == 0 and pip._transform_mirrored is False
        f3 = _make_frame_image(160, 90, (210, 50, 50), (50, 90, 210))
        player.sink_widget.emit_frame(f3)
        assert pip._display_frame_image().pixelColor(20, 45).red() > 170

        player._frame_transform.toggle_mirror()
        assert pip._sink is player.sink_transform
        assert pip._transform_mirrored is True
        disp_mir = pip._display_frame_image()
        # Left pixel becomes blue after horizontal mirror!
        assert disp_mir.pixelColor(20, 45).blue() > 170
        assert disp_mir.pixelColor(140, 45).red() > 170

        # Subsequent live frame on sink_transform continues updating without freezing!
        f4 = _make_frame_image(160, 90, (20, 180, 220), (220, 90, 20))
        player.sink_transform.emit_frame(f4)
        assert pip._frame_img is f4
        disp_f4 = pip._display_frame_image()
        assert disp_f4.pixelColor(20, 45).red() > 170
        assert disp_f4.pixelColor(140, 45).blue() > 170
        assert not pip.grab().isNull()

        # Safe weak-guard when host transform / player C++ object is deleted before detach/shutdown
        shiboken6.delete(player)
        player = None
        assert pip._get_transform_owner() is None
        pip.detach()
        pip.shutdown()
    finally:
        if player is not None and shiboken6.isValid(player):
            player.deleteLater()
        pip.shutdown()
        pip.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 7. Static Guards: 0 #RRGGBB Hex, 0 Bare except:pass, QMenu/QDialog deleteLater, Tooltips <= 20
# ==============================================================================
def test_d03_static_hygiene_zero_hex_zero_bare_except_tooltip_limits_and_dialog_cleanup() -> None:
    studio_dir = _REPO_ROOT / "cozone" / "gui" / "studio"
    for fname in ("cinema_player_window.py", "pip_window.py"):
        src = (studio_dir / fname).read_text(encoding="utf-8")
        assert not _HEX_RE.search(src), f"Hardcoded hex literal found in {fname}: {_HEX_RE.findall(src)}"

        tree = ast.parse(src)
        for node in ast.walk(tree):
            # Tooltips <= 20 visible chars
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                    compact = re.sub(r"\s+", "", node.args[-1].value)
                    assert len(compact) <= 20, f"{fname}:{node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"
            # Zero bare `except Exception: pass`
            if isinstance(node, ast.ExceptHandler):
                is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
                if is_broad and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    pytest.fail(f"Bare except Exception: pass found in {fname}:{node.lineno}")
            # Any QMenu(self) / QDialog(self) in owned files must have matching deleteLater() in same function
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                creates_popup = any(
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id in ("QMenu", "QDialog")
                    for sub in ast.walk(node)
                )
                if creates_popup:
                    has_delete_later = any(
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "deleteLater"
                        for sub in ast.walk(node)
                    )
                    assert has_delete_later, f"{fname}:{node.name} creates QMenu/QDialog without deleteLater()"

    # Zero privacy_gate hits across all D03 owned files
    from tools import privacy_gate

    needles = privacy_gate.words()
    if needles:
        owned = (
            studio_dir / "cinema_player_window.py",
            studio_dir / "pip_window.py",
            _REPO_ROOT / "tests" / "test_v140_d03_cinema_window_pip.py",
        )
        for fp in owned:
            raw = fp.name.encode("utf-8") + b"\n" + fp.read_bytes()
            assert not privacy_gate.hit(raw, needles), f"privacy_gate hit in {fp.relative_to(_REPO_ROOT)}"


# ==============================================================================
# 8. Real Offscreen 1260x830 Screenshots of CinemaPlayerWindow & MiniPiPWindow
# ==============================================================================
def test_capture_d03_1260x830_screenshots_obsidian_and_alabaster(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow
    from cozone.gui.studio.pip_window import MiniPiPWindow

    shot_dirs: list[Path] = []
    if env_dir := os.environ.get("D03_SHOTS"):
        shot_dirs.append(Path(env_dir))
    if brain_dir := os.environ.get("D03_BRAIN_SHOTS"):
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

    ep_info = QLabel("路线：主线 · 1080P  |  单顶栏 + 异步进度写入", win._watch_side)
    ep_info.setProperty("role", "muted")
    ep_info.setTextFormat(Qt.PlainText)
    win._watch_side.body_layout().addWidget(ep_info)
    for i in range(1, 5):
        b = QPushButton(f"第{i:02d}集" + (" · 播放中" if i == 1 else ""), win._watch_side)
        b.setProperty("tier", "primary" if i == 1 else "ghost")
        b.setFixedHeight(32)
        win._watch_side.body_layout().addWidget(b)
    win._watch_side.body_layout().addStretch(1)

    # Also render a dedicated 1260x830 MiniPiPWindow showcase card (normal + rotated 90° + mirrored)
    pip_showcase = QWidget()
    pip_showcase.setObjectName("cinemaPlayerWindow")
    pip_showcase.setAttribute(Qt.WA_StyledBackground, True)
    sc_lay = QVBoxLayout(pip_showcase)
    sc_lay.setContentsMargins(36, 28, 36, 28)
    sc_lay.setSpacing(18)
    sc_title = QLabel("MiniPiPWindow · 旋转 / 镜像实时帧同步验证", pip_showcase)
    sc_title.setProperty("role", "title")
    sc_title.setTextFormat(Qt.PlainText)
    sc_lay.addWidget(sc_title)

    pip_norm = MiniPiPWindow(pip_showcase)
    pip_norm.setWindowFlags(Qt.Widget)
    pip_norm.setFixedSize(560, 315)
    pip_norm.set_title("星海航道 · 第01集（原画 0°）")

    pip_rot = MiniPiPWindow(pip_showcase)
    pip_rot.setWindowFlags(Qt.Widget)
    pip_rot.setFixedSize(560, 315)
    pip_rot.set_title("星海航道 · 第01集（旋转 90° · 镜像同步）")
    pip_rot._transform_rotation = 90
    pip_rot._transform_mirrored = True

    sc_lay.addWidget(pip_norm, 0, Qt.AlignHCenter)
    sc_lay.addWidget(pip_rot, 0, Qt.AlignHCenter)
    sc_lay.addStretch(1)

    try:
        item = _sample_item(title="星海航道")
        win.resize(1260, 830)
        win.show()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        win.set_title("星海航道 · 第01集")
        win.set_drawer_open(True)
        player.set_series_skip_prefs(30, 90, announce=False)
        player._on_dur(2_700_000)
        mp.pos = 1_260_000
        player._on_pos(1_260_000)
        player.seek_slider.set_buffer_progress(0.76)

        pip_showcase.resize(1260, 830)
        pip_showcase.show()

        for th_name in STUDIO_THEMES:
            studio_theme.apply(th_name, app=qapp)
            qapp.setPalette(build_studio_palette(th_name, accent_key=studio_theme.accent_key))
            win.apply_theme()
            player.apply_theme()
            pip_norm.apply_theme()
            pip_rot.apply_theme()
            t = studio_theme.token
            pip_showcase.setStyleSheet(f"QWidget#cinemaPlayerWindow {{ background: {t('bg')}; }}")
            win.resize(1260, 830)
            pip_showcase.resize(1260, 830)
            qapp.processEvents()

            # Verify single header in windowed mode during capture
            assert win._watch_hdr.isVisible() is True
            assert player._top_bar.isVisible() is False

            # Paint crisp theme-aware stage preview frame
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
            p.drawText(canvas.rect().adjusted(0, -24, 0, -24), Qt.AlignCenter, "星海航道 · 第01集  [1080P · 主线]")
            p.setPen(QColor(t("muted")))
            p.setFont(mono_font(10.5, bold=False))
            p.drawText(
                canvas.rect().adjusted(0, 22, 0, 22),
                Qt.AlignCenter,
                "21:00 / 45:00  ·  单顶栏大视口  ·  M/B/X/C/Z/,/./[/] 快捷键",
            )
            p.end()
            player._placeholder.setPixmap(QPixmap.fromImage(canvas))
            player._stage_stack.setCurrentWidget(player._placeholder)

            # Paint live PiP frame into both showcase previews
            pip_frame = QImage(640, 360, QImage.Format_ARGB32)
            pp = QPainter(pip_frame)
            pp.setRenderHint(QPainter.Antialiasing, True)
            pg = QLinearGradient(0, 0, 640, 360)
            pg.setColorAt(0.0, QColor(t("card2")))
            pg.setColorAt(1.0, QColor(t("surface")))
            pp.fillRect(pip_frame.rect(), pg)
            pp.setPen(QColor(t("text")))
            pp.setFont(mono_font(15.0, bold=True))
            pp.drawText(pip_frame.rect(), Qt.AlignCenter, "COZONE PiP · 帧同步")
            pp.end()
            pip_norm._frame_img = pip_frame
            pip_norm._cached_display_key = None
            pip_norm.update()
            pip_rot._frame_img = pip_frame
            pip_rot._cached_display_key = None
            pip_rot.update()
            qapp.processEvents()

            win_pix = win.grab()
            pip_pix = pip_showcase.grab()
            assert win_pix.width() == 1260 and win_pix.height() == 830
            assert pip_pix.width() == 1260 and pip_pix.height() == 830
            for out_dir in shot_dirs:
                f_win = out_dir / f"D03_cinema_window_{th_name}.png"
                f_pip = out_dir / f"D03_pip_window_{th_name}.png"
                assert win_pix.save(str(f_win), "PNG")
                assert pip_pix.save(str(f_pip), "PNG")
                assert f_win.is_file() and f_win.stat().st_size > 16_384
                assert f_pip.is_file() and f_pip.stat().st_size > 12_000
    finally:
        pip_norm.shutdown()
        pip_rot.shutdown()
        pip_showcase.close()
        pip_showcase.deleteLater()
        win.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)

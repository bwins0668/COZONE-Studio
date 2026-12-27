"""COZONE Studio v1.5.0 E13 offline tests for Portal Video Window:
1. 85% / <=60s Queue Pre-Resolve & Prewarm (`next_item_prewarm_requested`, once per item).
2. Zero-Jump Floating Fullscreen `tool_row` detached from QVBoxLayout directly above `_ctrl_bar` +
   Queue-mode `next_ep_btn` visibility in fullscreen.
3. Pro Keys (`S`, `A`, `I`, `N`, `P`, `[`, `]`, `\\`, `Shift+[/]`, `Ctrl+[/]/\\`), Privacy Clipboard-Only
   Native Frame Screenshot with `FrameTransform` (zero dialog, zero disk write), and True 5-Mode
   Zero-Reparenting Aspect Ratio (`适应 / 铺满裁切 / 16:9 / 4:3 / 21:9`).
4. Strict Privacy Gate: zero `FORBIDDEN_DISCLOSURE_RE` in UI/copy, 0 `#RRGGBB` hex literals,
   0 bare `except Exception: pass`, tooltips <= 20 chars, >= 4.5:1 WCAG contrast in `obsidian` & `alabaster`.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QImage, QMouseEvent
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QWidget,
)

from cozone.core import db_credentials, settings
from cozone.core.cinema_models import CinemaItem
from cozone.core.javdb_models import JavdbStreamCandidate
from cozone.gui.studio import javdb_player_host as host_mod
from cozone.gui.studio import javdb_player_window as player_mod
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tools.release_gate import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


@pytest.fixture(autouse=True)
def _isolated_offline_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import urllib.request
    import requests

    def _forbid(*_args, **_kwargs):
        raise RuntimeError("offline test: external network call forbidden")

    monkeypatch.setattr(requests.Session, "request", _forbid)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid)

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
    monkeypatch.setenv("COZONE_NO_DESKTOP_SHORTCUT", "1")
    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    return app_root


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _sample_widget_contrast(root: QWidget, widget: QWidget) -> tuple[QColor, QColor, float]:
    img = root.grab().toImage()
    pos = widget.mapTo(root, QPoint(0, 0))
    rect = QRect(pos.x(), pos.y(), widget.width(), widget.height()).intersected(img.rect())
    assert rect.width() > 2 and rect.height() > 2, f"widget {widget.objectName()!r} has empty rect {rect}"
    counts: dict[int, int] = {}
    for yy in range(rect.top(), rect.bottom() + 1):
        for xx in range(rect.left(), rect.right() + 1):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    assert counts
    dom_rgb = max(counts.items(), key=lambda kv: kv[1])[0]
    bg = QColor((dom_rgb >> 16) & 0xFF, (dom_rgb >> 8) & 0xFF, dom_rgb & 0xFF)
    best_fg = bg
    best_ratio = 1.0
    for rgb in counts:
        cand = QColor((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)
        ratio = _contrast_ratio(cand, bg)
        if ratio > best_ratio:
            best_ratio = ratio
            best_fg = cand
    return bg, best_fg, best_ratio


class _FakeVideoFrame:
    def __init__(self, image: QImage | None) -> None:
        self._img = image

    def isValid(self) -> bool:  # noqa: N802
        return self._img is not None and not self._img.isNull()

    def toImage(self) -> QImage:  # noqa: N802
        return self._img.copy() if self._img is not None else QImage()


class _FakeVideoSink(QObject):
    videoFrameChanged = Signal(object)

    def __init__(self, image: QImage | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._frame = _FakeVideoFrame(image)

    def set_image(self, image: QImage | None) -> None:
        self._frame = _FakeVideoFrame(image)

    def videoFrame(self) -> _FakeVideoFrame:  # noqa: N802
        return self._frame


class _FakeVideoWidget(QWidget):
    """Lightweight child widget implementing QVideoWidget's aspectRatioMode contract."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._aspect_mode = Qt.KeepAspectRatio

    def setAspectRatioMode(self, mode) -> None:  # noqa: N802
        self._aspect_mode = mode

    def aspectRatioMode(self):  # noqa: N802
        return self._aspect_mode


class _FakeMp(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None, *, dur_ms: int = 3_600_000, sink: _FakeVideoSink | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = int(dur_ms)
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self._sink = sink

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, min(self.dur, int(ms)))
        self.positionChanged.emit(self.pos)

    def duration(self) -> int:
        return self.dur

    def set_duration(self, dur_ms: int) -> None:
        self.dur = max(0, int(dur_ms))
        self.durationChanged.emit(self.dur)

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

    def setSource(self, _url) -> None:  # noqa: N802
        pass

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self.rate = float(rate)

    def playbackRate(self) -> float:  # noqa: N802
        return self.rate

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return self._sink

    def setVideoSink(self, sink) -> None:  # noqa: N802
        self._sink = sink


def _demo_item(idx: int, *, title_suffix: str = "星海巡航样片") -> CinemaItem:
    code = f"DEMO-{100 + idx}"
    return CinemaItem(
        key=f"site_a:v-{100 + idx}",
        title=f"{code} {title_suffix}",
        source_id="site_a",
        source_name="示例线路",
        vod_id=f"v-{100 + idx}",
        remarks=f"{code} · 60 分钟",
    )


def _demo_cand(idx: int, quality: str = "1080p") -> JavdbStreamCandidate:
    return JavdbStreamCandidate(
        url=f"https://cdn.example.invalid/e13/{idx}/index.m3u8",
        label=f"线路 {idx}",
        kind="full",
        quality=quality,
    )


def _make_stub_window(qapp: QApplication, *, dur_ms: int = 3_600_000, sink: _FakeVideoSink | None = None):
    win = player_mod.JavdbPlayerWindow(lambda: None)
    calls: list[SimpleNamespace] = []

    def _play_episode(item, route, ep, *, resume_ms=0, headers=None, **_kw):
        if win.player._mp is None:
            win.player._mp = _FakeMp(win, dur_ms=dur_ms, sink=sink)
        win.player._cur_item = item
        win.player._cur_route = route
        win.player._cur_episode = ep
        win.player._cur_raw_url = ep.url
        win.player._playback_generation += 1
        win.player._dur_ms = win.player._mp.dur
        win.player._mp.pos = int(resume_ms or 0)
        win.player._mp.play()
        calls.append(
            SimpleNamespace(
                item=item,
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


def _make_corner_test_image(w: int = 12, h: int = 6) -> QImage:
    img = QImage(w, h, QImage.Format_ARGB32)
    img.fill(QColor(20, 20, 24))
    img.setPixelColor(0, 0, QColor(255, 0, 0))          # TL = Red
    img.setPixelColor(w - 1, 0, QColor(0, 255, 0))      # TR = Green
    img.setPixelColor(0, h - 1, QColor(0, 0, 255))      # BL = Blue
    img.setPixelColor(w - 1, h - 1, QColor(255, 255, 0))  # BR = Yellow
    return img


# ==============================================================================
# 1. 85% / <=60s Queue Pre-Resolve & Prewarm
# ==============================================================================


def test_queue_85_percent_and_60s_tail_prewarm_emits_once_per_item(qapp: QApplication) -> None:
    win = _make_stub_window(qapp, dur_ms=3_600_000)
    try:
        prewarmed: list[CinemaItem] = []
        win.next_item_prewarm_requested.connect(prewarmed.append)

        it1, it2, it3 = _demo_item(1), _demo_item(2), _demo_item(3)
        cands = [_demo_cand(1, "1080p"), _demo_cand(2, "720p")]
        assert win.play(it1, cands, headers_for=lambda _u: {}) is True
        assert win.enqueue(it2) is True
        assert win.enqueue(it3) is True
        qapp.processEvents()

        mp = win.player._mp
        assert mp is not None

        # Just below 85% and > 60s remaining -> NO prewarm yet.
        mp.setPosition(int(3_600_000 * 0.85) - 1)
        qapp.processEvents()
        assert prewarmed == []

        # Exact 85% threshold (540s remaining > 60s) -> emits once for it2.
        mp.setPosition(int(3_600_000 * 0.85))
        qapp.processEvents()
        assert [it.vod_id for it in prewarmed] == [it2.vod_id]

        # Subsequent position ticks, progress snapshots, player prewarm signal & line switch NEVER duplicate.
        mp.setPosition(3_200_000)
        mp.setPosition(3_550_000)
        win.player.progress_snapshot.emit(it1, "r", 0, "ep", cands[0].url, 3_560_000, 3_600_000)
        win.player.prewarm_next_requested.emit()
        win.line_combo.activated.emit(1)
        mp.setPosition(3_570_000)
        qapp.processEvents()
        assert [it.vod_id for it in prewarmed] == [it2.vod_id]

        # Advance to it2 -> triggers once for it3 at 85%.
        assert win.play(it2, cands, headers_for=lambda _u: {}) is True
        qapp.processEvents()
        mp.setPosition(100_000)
        qapp.processEvents()
        assert [it.vod_id for it in prewarmed] == [it2.vod_id]
        mp.setPosition(int(3_600_000 * 0.85))
        qapp.processEvents()
        assert [it.vod_id for it in prewarmed] == [it2.vod_id, it3.vod_id]

        # Advance to last item (no successor) -> never emits even at 95%.
        assert win.play(it3, cands, headers_for=lambda _u: {}) is True
        qapp.processEvents()
        mp.setPosition(int(3_600_000 * 0.95))
        qapp.processEvents()
        assert [it.vod_id for it in prewarmed] == [it2.vod_id, it3.vod_id]

        # Short video (180s = 3 min): (duration - pos) <= 60_000 triggers even below 85% (at 66.7%).
        win.stop_and_close()
        prewarmed.clear()
        mp.set_duration(180_000)
        assert win.play(it1, cands, headers_for=lambda _u: {}) is True
        assert win.enqueue(it2) is True
        qapp.processEvents()
        mp.setPosition(119_000)  # 61s remaining, 66.1%
        qapp.processEvents()
        assert prewarmed == []
        mp.setPosition(120_000)  # exactly 60s remaining
        qapp.processEvents()
        assert [it.vod_id for it in prewarmed] == [it2.vod_id]

        # Preview playback & sleep="end" suppress queue prewarm.
        win.stop_and_close()
        prewarmed.clear()
        assert win.play(it1, cands, is_preview=True, headers_for=lambda _u: {}) is True
        assert win.enqueue(it2) is True
        mp.setPosition(150_000)
        qapp.processEvents()
        assert prewarmed == []

        win.stop_and_close()
        assert win.play(it1, cands, headers_for=lambda _u: {}) is True
        assert win.enqueue(it2) is True
        win.sleep.set("end")
        mp.setPosition(160_000)
        qapp.processEvents()
        assert prewarmed == []

        # prewarm_next_stream helper delegates cleanly to player.prewarm_next_episode.
        seen_prewarm_args: list[tuple[str, dict | None, bool, str]] = []
        win.player.prewarm_next_episode = lambda url, *, headers=None, background=True, episode_name="": (
            seen_prewarm_args.append((url, headers, background, episode_name)) or "http://127.0.0.1:49000/p"
        )
        res_url = win.prewarm_next_stream(
            "https://cdn.example.invalid/next.m3u8",
            headers={"Referer": "https://ref.example.invalid/"},
            episode_name="DEMO-102",
        )
        assert res_url == "http://127.0.0.1:49000/p"
        assert seen_prewarm_args == [
            ("https://cdn.example.invalid/next.m3u8", {"Referer": "https://ref.example.invalid/"}, True, "DEMO-102")
        ]
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. Zero-Jump Floating Fullscreen tool_row & Queue next_ep_btn
# ==============================================================================


def test_fullscreen_floating_tool_row_zero_jump_and_queue_next_ep_btn(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_stub_window(qapp)
    monkeypatch.setattr(QCursor, "pos", lambda: QPoint(-9999, -9999))
    try:
        it1, it2 = _demo_item(1), _demo_item(2)
        cands = [_demo_cand(1, "1080p"), _demo_cand(2, "720p")]
        assert win.play(it1, cands, headers_for=lambda _u: {}) is True
        assert win.enqueue(it2) is True
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        # Windowed baseline: tool_row is inside _left_lay and next_ep_btn is visible.
        assert win._left_lay.indexOf(win.tool_row) >= 0
        assert win.tool_row.property("floatingOverlay") is False
        assert win.player.next_ep_btn.isVisible() is True

        # Enter fullscreen: tool_row detached from QVBoxLayout, hidden on clean entry.
        win.player.toggle_fullscreen()
        qapp.processEvents()
        assert win._fullscreen is True
        assert win._left_lay.indexOf(win.tool_row) == -1
        assert win.tool_row.property("floatingOverlay") is True
        assert win.tool_row.isHidden() is True

        stage_geo_before = QRect(win.player._stage_stack.geometry())
        host_geo_before = QRect(win.host.geometry())

        # Wake fullscreen controls via MouseMove -> 0px vertical video jump!
        move_ev = QMouseEvent(
            QEvent.MouseMove,
            QPointF(260.0, 260.0),
            QPointF(260.0, 260.0),
            Qt.NoButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        QApplication.sendEvent(win.player._stage_stack, move_ev)
        qapp.processEvents()

        assert win.tool_row.isVisible() is True
        assert win.player._ctrl_bar.isVisible() is True
        assert win.player.next_ep_btn.isVisible() is True
        assert win.player._stage_stack.geometry() == stage_geo_before
        assert win.host.geometry() == host_geo_before

        # tool_row is stacked directly above _ctrl_bar with zero overlap!
        ctrl_top_in_left = win.player._ctrl_bar.mapTo(win._left_pane, QPoint(0, 0)).y()
        tool_bottom_in_left = win.tool_row.geometry().top() + win.tool_row.height()
        assert abs(tool_bottom_in_left - ctrl_top_in_left) <= 1, (
            f"tool_row bottom ({tool_bottom_in_left}) should stack directly above _ctrl_bar top ({ctrl_top_in_left})"
        )
        assert win.tool_row.width() == win.host.width()

        # Direct set_fullscreen_state(True) must NEVER hide next_ep_btn in queue mode!
        win.player.set_fullscreen_state(True)
        qapp.processEvents()
        assert win.player.next_ep_btn.isVisible() is True

        # Resizing in fullscreen repositions floating tool_row right above _ctrl_bar!
        win.resize(1380, 860)
        qapp.processEvents()
        ctrl_top_resized = win.player._ctrl_bar.mapTo(win._left_pane, QPoint(0, 0)).y()
        tool_bottom_resized = win.tool_row.geometry().top() + win.tool_row.height()
        assert abs(tool_bottom_resized - ctrl_top_resized) <= 1
        assert win.tool_row.width() == win.host.width()

        # Auto-hide after idle timeout also produces 0px stage jump!
        stage_geo_resized = QRect(win.player._stage_stack.geometry())
        win._on_controls_idle_timeout()
        qapp.processEvents()
        assert win.tool_row.isHidden() is True
        assert win.player._stage_stack.geometry() == stage_geo_resized

        # Exit fullscreen: tool_row cleanly restored into _left_lay and visible.
        win.player.exit_fullscreen()
        qapp.processEvents()
        assert win._fullscreen is False
        assert win._left_lay.indexOf(win.tool_row) >= 0
        assert win.tool_row.property("floatingOverlay") is False
        assert win.tool_row.isVisible() is True
        assert win.player.next_ep_btn.isVisible() is True

        # Clicking next_ep_btn resolves next queued item.
        resolved: list[CinemaItem] = []
        win.resolve_requested.connect(resolved.append)
        QTest.mouseClick(win.player.next_ep_btn, Qt.LeftButton)
        qapp.processEvents()
        assert [it.vod_id for it in resolved] == [it2.vod_id]
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. Pro Keys, Privacy Clipboard Screenshot & 5-Mode Zero-Reparent Aspect Ratio
# ==============================================================================


def test_pro_keys_forwarding_subtitle_audio_sync_hud_and_queue_nav(qapp: QApplication) -> None:
    win = _make_stub_window(qapp)
    try:
        it1, it2 = _demo_item(1), _demo_item(2)
        assert win.play(it1, [_demo_cand(1)], headers_for=lambda _u: {}) is True
        assert win.enqueue(it2) is True
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        resolved: list[CinemaItem] = []
        win.resolve_requested.connect(resolved.append)

        # A key cycles all 5 aspect modes cleanly with OSD feedback.
        expected_modes = ("fill", "16:9", "4:3", "21:9", "fit")
        expected_labels = ("铺满裁切", "16:9", "4:3", "21:9", "适应")
        for mode, lbl in zip(expected_modes, expected_labels):
            QTest.keyClick(win.panel, Qt.Key_A)
            qapp.processEvents()
            assert win.player.aspect_mode() == mode
            assert lbl in win.player._last_osd_text

        # I key toggles tech HUD ON and OFF from any child focus target.
        assert win.player._show_tech_hud is False
        QTest.keyClick(win.player.play_btn, Qt.Key_I)
        qapp.processEvents()
        assert win.player._show_tech_hud is True
        assert "统计信息" in win.player._last_osd_text
        QTest.keyClick(win, Qt.Key_I)
        qapp.processEvents()
        assert win.player._show_tech_hud is False

        # N / P navigate queue forward and backward.
        QTest.keyClick(win.player, Qt.Key_N)
        qapp.processEvents()
        assert [it.vod_id for it in resolved] == [it2.vod_id]

        assert win.play(it2, [_demo_cand(1)], headers_for=lambda _u: {}) is True
        qapp.processEvents()
        QTest.keyClick(win.panel, Qt.Key_P)
        qapp.processEvents()
        assert resolved[-1].vod_id == it1.vod_id

        # Subtitle fine sync ([ / ] = +/-100ms), coarse sync (Shift+[/] = +/-500ms), reset (\ = 0ms).
        assert win.player._sub_offset_ms == 0
        QTest.keyClick(win, Qt.Key_BracketRight)
        qapp.processEvents()
        assert win.player._sub_offset_ms == 100
        QTest.keyClick(win.player, Qt.Key_BracketLeft)
        qapp.processEvents()
        assert win.player._sub_offset_ms == 0
        QTest.keyClick(win, Qt.Key_BracketRight, Qt.ShiftModifier)
        qapp.processEvents()
        assert win.player._sub_offset_ms == 500
        QTest.keyClick(win, Qt.Key_BraceLeft, Qt.ShiftModifier)
        qapp.processEvents()
        assert win.player._sub_offset_ms == 0
        QTest.keyClick(win, Qt.Key_BracketLeft, Qt.ShiftModifier)
        qapp.processEvents()
        assert win.player._sub_offset_ms == -500
        QTest.keyClick(win, Qt.Key_Backslash)
        qapp.processEvents()
        assert win.player._sub_offset_ms == 0

        # Audio sync (Ctrl+[ / Ctrl+] = +/-100ms, Ctrl+\ = 0ms reset).
        assert win.player.audio_offset_ms() == 0
        QTest.keyClick(win, Qt.Key_BracketRight, Qt.ControlModifier)
        qapp.processEvents()
        assert win.player.audio_offset_ms() == 100
        assert "+0.1s" in win.player._last_osd_text
        QTest.keyClick(win.panel, Qt.Key_BracketLeft, Qt.ControlModifier)
        qapp.processEvents()
        assert win.player.audio_offset_ms() == 0
        QTest.keyClick(win, Qt.Key_BracketLeft, Qt.ControlModifier)
        qapp.processEvents()
        assert win.player.audio_offset_ms() == -100
        QTest.keyClick(win, Qt.Key_Backslash, Qt.ControlModifier)
        qapp.processEvents()
        assert win.player.audio_offset_ms() == 0

        # Keys are suppressed while a text input widget holds focus.
        edit = QLineEdit(win)
        edit.show()
        edit.setFocus()
        qapp.processEvents()
        QTest.keyClick(edit, Qt.Key_A)
        qapp.processEvents()
        assert win.player.aspect_mode() == "fit"
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_privacy_clipboard_screenshot_native_frame_with_transform_zero_disk_zero_dialog(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src_img = _make_corner_test_image(12, 6)
    sink = _FakeVideoSink(src_img)
    win = _make_stub_window(qapp, sink=sink)

    def _forbid_dialog(*_args, **_kwargs):
        raise AssertionError("Privacy screenshot must NEVER open a blocking QMessageBox dialog")

    monkeypatch.setattr(QMessageBox, "question", _forbid_dialog)
    monkeypatch.setattr(QMessageBox, "information", _forbid_dialog)
    monkeypatch.setattr(QMessageBox, "warning", _forbid_dialog)

    try:
        assert win.play(_demo_item(1), [_demo_cand(1)], headers_for=lambda _u: {}) is True
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        before_files = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
        QGuiApplication.clipboard().clear()

        # 1) Plain S key captures native videoSink().videoFrame().toImage() to clipboard ONLY.
        QTest.keyClick(win, Qt.Key_S)
        qapp.processEvents()
        cb_img = QGuiApplication.clipboard().image()
        assert not cb_img.isNull()
        assert (cb_img.width(), cb_img.height()) == (12, 6)
        assert cb_img.pixelColor(0, 0).getRgb()[:3] == (255, 0, 0)
        assert cb_img.pixelColor(11, 0).getRgb()[:3] == (0, 255, 0)
        assert "剪贴板" in win.player._last_osd_text

        # 2) Rotate 90° + Mirror H via FrameTransform -> S applies exact transform matrix!
        win.transform.rotate()
        win.transform.toggle_mirror()
        qapp.processEvents()
        assert win.transform.rotation == 90 and win.transform.mirrored is True

        QTest.keyClick(win.player, Qt.Key_S)
        qapp.processEvents()
        xf_img = QGuiApplication.clipboard().image()
        assert not xf_img.isNull()
        assert (xf_img.width(), xf_img.height()) == (6, 12)
        # Rotate 90° CW then mirror H: TL=(255,0,0), TR=(0,0,255), BL=(0,255,0)
        assert xf_img.pixelColor(0, 0).getRgb()[:3] == (255, 0, 0)
        assert xf_img.pixelColor(5, 0).getRgb()[:3] == (0, 0, 255)
        assert xf_img.pixelColor(0, 11).getRgb()[:3] == (0, 255, 0)

        # 3) Direct player.capture_screenshot() (e.g. right-click menu) also stays clipboard-only.
        QGuiApplication.clipboard().clear()
        out = win.player.capture_screenshot()
        assert out == ""
        assert not QGuiApplication.clipboard().image().isNull()

        # Zero new PNG or temporary files written anywhere on disk!
        after_files = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
        new_files = after_files - before_files
        assert not any(name.endswith((".png", ".jpg", ".tmp")) for name in new_files), new_files
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_five_mode_aspect_ratio_viewport_zero_reparent_and_persistence(qapp: QApplication) -> None:
    host = host_mod.JavdbPlayerHost(lambda: None, standalone=True)
    try:
        pl = host.player
        assert pl._ASPECTS == (
            ("fit", "适应"),
            ("fill", "铺满裁切"),
            ("16:9", "16:9"),
            ("4:3", "4:3"),
            ("21:9", "21:9"),
        )
        vp = getattr(pl, "_portal_viewport", None) or getattr(pl, "_video_viewport", None)
        assert vp is not None

        vw = _FakeVideoWidget(vp)
        pl._video_widget = vw
        vp.set_video_widget(vw)
        original_parent = vw.parentWidget()
        assert original_parent is vp

        # Verify exact aspect geometry on ultrawide (2560x1080) and narrow (940x620) viewports.
        for cw, ch in ((2560, 1080), (940, 620)):
            vp.resize(cw, ch)
            qapp.processEvents()

            pl.set_aspect_mode("fit", announce=False)
            assert vw.parentWidget() is original_parent
            assert vw.geometry() == QRect(0, 0, cw, ch)
            assert vw.aspectRatioMode() == Qt.KeepAspectRatio

            pl.set_aspect_mode("fill", announce=False)
            assert vw.parentWidget() is original_parent
            assert vw.aspectRatioMode() == Qt.KeepAspectRatioByExpanding
            assert vw.width() >= cw and vw.height() >= ch

            for mode, target_ar in (("16:9", 16.0 / 9.0), ("4:3", 4.0 / 3.0), ("21:9", 21.0 / 9.0)):
                pl.set_aspect_mode(mode, announce=False)
                assert vw.parentWidget() is original_parent
                assert vw.aspectRatioMode() == Qt.IgnoreAspectRatio
                r = vw.geometry()
                assert r.left() >= 0 and r.top() >= 0
                assert r.right() <= cw - 1 and r.bottom() <= ch - 1
                assert abs((r.width() / float(r.height())) - target_ar) < 0.02, (cw, ch, mode, r)
                # Centered within 1px rounding tolerance.
                assert abs(r.center().x() - (cw // 2)) <= 1
                assert abs(r.center().y() - (ch // 2)) <= 1

        # Fullscreen toggle preserves parent (zero reparenting!).
        pl.set_aspect_mode("21:9", announce=False)
        pl.set_fullscreen_state(True)
        qapp.processEvents()
        assert vw.parentWidget() is original_parent
        pl.set_fullscreen_state(False)
        qapp.processEvents()
        assert vw.parentWidget() is original_parent

        # Persist & reload "21:9" cleanly from ui_state.ini.
        host.flush_ui_prefs()
        host2 = host_mod.JavdbPlayerHost(lambda: None, standalone=True)
        try:
            assert host2.player.aspect_mode() == "21:9"
        finally:
            host2.shutdown()
    finally:
        host.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. Strict Privacy, Zero Hex, Zero Bare Except Pass & Dual-Theme WCAG >= 4.5:1
# ==============================================================================


def test_e13_strict_hygiene_privacy_and_dual_theme_fullscreen_wcag(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for rel in ("cozone/gui/studio/javdb_player_window.py", "cozone/gui/studio/javdb_player_host.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert HEX_COLOR_RE.findall(src) == [], f"Hardcoded #hex color found in {rel}"
        tree = ast.parse(src)
        bare_exc_pass = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.ExceptHandler)
            and (node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception"))
            and len(node.body) == 1
            and isinstance(node.body[0], ast.Pass)
        ]
        assert bare_exc_pass == [], f"Bare except Exception: pass in {rel}: lines {bare_exc_pass}"

    for k_txt, v_txt in player_mod.SHORTCUTS:
        assert not FORBIDDEN_DISCLOSURE_RE.search(k_txt), k_txt
        assert not FORBIDDEN_DISCLOSURE_RE.search(v_txt), v_txt

    orig_theme = studio_theme._pref
    win = _make_stub_window(qapp)
    monkeypatch.setattr(QCursor, "pos", lambda: QPoint(-9999, -9999))
    try:
        it1, it2 = _demo_item(1), _demo_item(2)
        cands = [_demo_cand(1, "1080p"), _demo_cand(2, "720p")]
        assert win.play(it1, cands, headers_for=lambda _u: {}) is True
        assert win.enqueue(it2) is True
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        # Check all tooltips <= 20 non-whitespace chars and zero disclosure text across widgets.
        assert not FORBIDDEN_DISCLOSURE_RE.search(win.windowTitle())
        for w in win.findChildren(QWidget):
            if isinstance(w, (QLabel, QPushButton, QComboBox)):
                for attr in ("text", "toolTip", "accessibleName"):
                    fn = getattr(w, attr, None)
                    if callable(fn):
                        val = str(fn() or "")
                        assert not FORBIDDEN_DISCLOSURE_RE.search(val), f"disclosure leak in {w.objectName()}: {val!r}"
            tip = (w.toolTip() or "").strip()
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"tooltip > 20 chars on {w.objectName()}: {tip!r}"

        # Dual-theme WCAG >= 4.5:1 verification on floating fullscreen tool_row + next_ep_btn.
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            win.player.toggle_fullscreen()
            qapp.processEvents()
            win.wake_fullscreen_controls()
            qapp.processEvents()

            assert win._left_lay.indexOf(win.tool_row) == -1
            assert win.tool_row.isVisible() is True
            assert win.player.next_ep_btn.isVisible() is True

            for widget in (
                win.line_combo,
                win.quality_combo,
                win.ab_btn,
                win.sleep_btn,
                win.player.rate_btn,
                win.player.fs_btn,
            ):
                assert widget.isVisible(), f"[{theme_name}] fullscreen {widget.objectName()} hidden"
                bg, fg, ratio = _sample_widget_contrast(win, widget)
                assert ratio >= 4.5, (
                    f"[{theme_name}] fullscreen {widget.objectName()} contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )

            win.player.exit_fullscreen()
            qapp.processEvents()
    finally:
        win.shutdown()
        studio_theme.apply(orig_theme, app=qapp)
        _flush_qt(qapp)

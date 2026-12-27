"""v1.5.0 E04 tests: Lightbox Pro Video Controls, Fullscreen Stage, Clean Clipboard Screenshot & Safe Resume."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Qt, Signal
from PySide6.QtGui import QColor, QFocusEvent, QGuiApplication, QImage, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QWidget

from cozone.gui.studio.library_lightbox import (
    LightboxOverlay,
    _LightboxStageOsd,
    _TEMP_BOOST_OSD_TEXT,
)
from cozone.gui.studio.library_model import contrast_ratio
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, rounds: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(rounds):
        app.processEvents()


def _wait_ms(app: QApplication, ms: int) -> None:
    deadline = time.monotonic() + (ms / 1000.0)
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    _flush(app, 3)


def _composite_over(fg: QColor, backdrop: QColor) -> QColor:
    a = fg.alphaF()
    return QColor(
        int(round(fg.red() * a + backdrop.red() * (1.0 - a))),
        int(round(fg.green() * a + backdrop.green() * (1.0 - a))),
        int(round(fg.blue() * a + backdrop.blue() * (1.0 - a))),
    )


def _make_png(path: Path, color: str = "#3366aa", size: tuple[int, int] = (160, 120)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(size[0], size[1], QImage.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")
    return path


class _FakeEnum:
    def __init__(self, name: str) -> None:
        self.name = name

    def __str__(self) -> str:
        return self.name


class _FakeVideoFrame:
    def __init__(self, image: QImage | None) -> None:
        self._image = image

    def isValid(self) -> bool:  # noqa: N802
        return self._image is not None and not self._image.isNull()

    def toImage(self) -> QImage:  # noqa: N802
        return QImage() if self._image is None else self._image


class _FakeVideoSink:
    def __init__(self, image: QImage | None = None) -> None:
        self._frame = _FakeVideoFrame(image)

    def set_image(self, image: QImage | None) -> None:
        self._frame = _FakeVideoFrame(image)

    def videoFrame(self) -> _FakeVideoFrame:  # noqa: N802
        return self._frame


class _FakeVideoWidget(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.aspect_modes: list[object] = []

    def setAspectRatioMode(self, mode) -> None:  # noqa: N802
        self.aspect_modes.append(mode)


class _FakeAudioOutput(QObject):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._volume = 1.0
        self._muted = False

    def volume(self) -> float:
        return self._volume

    def setVolume(self, v: float) -> None:  # noqa: N802
        self._volume = max(0.0, min(1.0, float(v)))

    def isMuted(self) -> bool:  # noqa: N802
        return self._muted

    def setMuted(self, m: bool) -> None:  # noqa: N802
        self._muted = bool(m)


class _FakeProMediaPlayer(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)

    def __init__(self, parent: QObject | None = None, *, sink_image: QImage | None = None) -> None:
        super().__init__(parent)
        self._pos = 0
        self._dur = 0
        self._rate = 1.0
        self._state = _FakeEnum("StoppedState")
        self._status = _FakeEnum("LoadingMedia")
        self._sink = _FakeVideoSink(sink_image)
        self.seeks: list[int] = []
        self.rate_history: list[float] = []
        self.sources: list[str] = []
        self.play_calls = 0
        self.pause_calls = 0
        self.stop_calls = 0
        self.video_output = None
        self.audio_output = None

    def setAudioOutput(self, ao) -> None:  # noqa: N802
        self.audio_output = ao

    def setVideoOutput(self, vw) -> None:  # noqa: N802
        self.video_output = vw

    def videoSink(self) -> _FakeVideoSink:  # noqa: N802
        return self._sink

    def setSource(self, url) -> None:  # noqa: N802
        self.sources.append(url.toLocalFile() if hasattr(url, "toLocalFile") else str(url))
        self._pos = 0
        self._dur = 0
        self._status = _FakeEnum("LoadingMedia")

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self._rate = float(rate)
        self.rate_history.append(self._rate)

    def playbackRate(self) -> float:  # noqa: N802
        return self._rate

    def playbackState(self) -> _FakeEnum:  # noqa: N802
        return self._state

    def mediaStatus(self) -> _FakeEnum:  # noqa: N802
        return self._status

    def play(self) -> None:
        self.play_calls += 1
        self._state = _FakeEnum("PlayingState")
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self.pause_calls += 1
        self._state = _FakeEnum("PausedState")
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.stop_calls += 1
        self._pos = 0
        self._state = _FakeEnum("StoppedState")
        self.playbackStateChanged.emit(self._state)

    def position(self) -> int:
        return self._pos

    def duration(self) -> int:
        return self._dur

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self._pos = max(0, int(ms))
        self.seeks.append(self._pos)
        self.positionChanged.emit(self._pos)

    def emit_duration(self, dur_ms: int) -> None:
        self._dur = max(0, int(dur_ms))
        self.durationChanged.emit(self._dur)

    def emit_status(self, name: str) -> None:
        self._status = _FakeEnum(name)
        self.mediaStatusChanged.emit(self._status)


def _setup_video_lightbox(
    qapp: QApplication,
    tmp_path: Path,
    *,
    sink_image: QImage | None = None,
    autoplay: bool = True,
    resume_ms: int | None = None,
    duration_ms: int = 120_000,
    initial_pos_ms: int = 30_000,
    load_immediately: bool = True,
):
    src_dir = tmp_path / "library_src"
    src_dir.mkdir(parents=True, exist_ok=True)
    vid = src_dir / "sample_clip.mp4"
    vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 128)
    out_dir = tmp_path / "out_root"
    out_dir.mkdir(parents=True, exist_ok=True)

    lb = LightboxOverlay()
    lb.set_out_dir(out_dir)
    mp = _FakeProMediaPlayer(lb, sink_image=sink_image)
    ao = _FakeAudioOutput(lb)
    vw = _FakeVideoWidget(lb._stage_stack)
    lb._stage_stack.addWidget(vw)
    lb._ensure_media_backend = lambda *, need_video=True: (
        setattr(lb, "_mp", mp)
        or setattr(lb, "_audio_out", ao)
        or (setattr(lb, "_video_widget", vw) if need_video else None)
        or setattr(lb, "_media_backend_ready", True)
        or (mp, ao, vw if need_video else None)
    )
    lb.resize(1260, 830)
    lb.show()
    row = {"id": 101, "platform": "bilibili", "work_id": "BV1e04", "author": "DemoUP", "caption": "Video stage"}
    lb.show_row(row, [{"path": str(vid)}], has_prev=True, has_next=True, autoplay=autoplay, resume_ms=resume_ms)
    _flush(qapp)
    if load_immediately:
        mp.emit_duration(duration_ms)
        mp.emit_status("LoadedMedia")
        if initial_pos_ms > 0 and not resume_ms:
            mp.setPosition(initial_pos_ms)
            mp.seeks.clear()
        _flush(qapp)
    return lb, mp, ao, vw, vid, out_dir


# ---------------------------------------------------------------------------
# 1. Seek Shortcuts (±5s, Shift±3s), Alt+Left/Right Work Switch & Long-Press 2.5x Boost
# ---------------------------------------------------------------------------

def test_media_seek_shortcuts_alt_navigation_and_long_press_25x_boost(qapp: QApplication, tmp_path: Path) -> None:
    lb, mp, _ao, _vw, _vid, _out_dir = _setup_video_lightbox(qapp, tmp_path, duration_ms=120_000, initial_pos_ms=30_000)
    try:
        assert lb._is_media_stage_active()
        nav: list[str] = []
        lb.prev_requested.connect(lambda: nav.append("prev"))
        lb.next_requested.connect(lambda: nav.append("next"))

        # Left = -5s seek (NOT prev work item)
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Left, Qt.NoModifier))
        assert mp.position() == 25_000
        assert nav == []
        assert lb._stage_osd.isVisible() and "快退 5s" in lb._stage_osd.text()

        # Right short tap (press + immediate release < 280ms) = +5s seek (NOT next work item)
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        assert mp.position() == 25_000  # defers until release so long-press won't double-seek
        lb.keyReleaseEvent(QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", False))
        assert mp.position() == 30_000
        assert nav == []
        assert "快进 5s" in lb._stage_osd.text()

        # Shift+Left = -3s, Shift+Right = +3s
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Left, Qt.ShiftModifier))
        assert mp.position() == 27_000
        assert "快退 3s" in lb._stage_osd.text()
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.ShiftModifier))
        assert mp.position() == 30_000
        assert "快进 3s" in lb._stage_osd.text()

        # Alt+Left / Alt+Right switch previous/next work items, and UI buttons still work
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Left, Qt.AltModifier))
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.AltModifier))
        lb.prev_btn.click()
        lb.next_btn.click()
        assert nav == ["prev", "next", "prev", "next"]

        # Set prior base rate to 1.25x before testing long-press 2.5x boost
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_C, Qt.NoModifier))
        assert mp.playbackRate() == pytest.approx(1.25)

        # Long-press Right: premature isAutoRepeat (<280ms) MUST NOT trigger 2.5x boost
        pos_before_hold = mp.position()
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", True))
        assert lb._temp_boost_active is False
        assert mp.playbackRate() == pytest.approx(1.25)

        # Wait >= 280ms -> engages 2.5x temporary fast-forward with persistent OSD
        _wait_ms(qapp, 320)
        assert lb._temp_boost_active is True
        assert mp.playbackRate() == pytest.approx(2.5)
        assert lb._stage_osd.isVisible()
        assert lb._stage_osd.is_persistent is True
        assert lb._stage_osd.text() == _TEMP_BOOST_OSD_TEXT == "2.5x 倍速快进中"

        # Auto-repeat KeyRelease MUST NOT end boost prematurely
        lb.keyReleaseEvent(QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", True))
        assert lb._temp_boost_active is True
        assert mp.playbackRate() == pytest.approx(2.5)

        # Real KeyRelease restores prior rate (1.25x) and does NOT jump +5s
        lb.keyReleaseEvent(QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", False))
        assert lb._temp_boost_active is False
        assert mp.playbackRate() == pytest.approx(1.25)
        assert mp.position() == pos_before_hold
        assert not lb._stage_osd.is_persistent

        # Engage 2.5x boost again -> focusOutEvent MUST restore prior rate and clear persistent OSD
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        _wait_ms(qapp, 320)
        assert lb._temp_boost_active is True
        assert mp.playbackRate() == pytest.approx(2.5)
        lb.focusOutEvent(QFocusEvent(QEvent.Type.FocusOut, Qt.ActiveWindowFocusReason))
        assert lb._temp_boost_active is False
        assert mp.playbackRate() == pytest.approx(1.25)
        assert not lb._stage_osd.isVisible()
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 2. Zero-Reparenting Fullscreen (F, Double-Click w/ 180ms Debounce, Esc-First)
# ---------------------------------------------------------------------------

def test_fullscreen_zero_reparenting_dblclick_debounce_and_esc_hierarchy(qapp: QApplication, tmp_path: Path) -> None:
    lb, mp, _ao, vw, _vid, _out_dir = _setup_video_lightbox(qapp, tmp_path)
    try:
        orig_parent = vw.parent()
        closed_events: list[bool] = []
        fs_events: list[bool] = []
        lb.closed.connect(lambda: closed_events.append(True))
        lb.fullscreen_toggled.connect(fs_events.append)

        # F toggles zero-reparenting Lightbox stage fullscreen
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_F, Qt.NoModifier))
        _flush(qapp)
        assert lb.is_fullscreen is True
        assert vw.parent() is orig_parent
        assert lb._top_bar_widget.isHidden()
        assert lb._side_panel.isHidden()
        assert lb._strip_row_widget.isHidden()
        assert fs_events == [True]

        # 1st Esc exits fullscreen FIRST without closing Lightbox
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        _flush(qapp)
        assert lb.is_fullscreen is False
        assert vw.parent() is orig_parent
        assert not lb._top_bar_widget.isHidden()
        assert not lb._side_panel.isHidden()
        assert closed_events == []
        assert fs_events == [True, False]

        # Double-click on video stage toggles fullscreen with ZERO play/pause hiccup
        play_before = mp.play_calls
        pause_before = mp.pause_calls
        pt = QPointF(vw.width() / 2.0, vw.height() / 2.0)
        gpt = vw.mapToGlobal(pt)
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonPress, pt, gpt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonRelease, pt, gpt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonDblClick, pt, gpt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonRelease, pt, gpt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        _wait_ms(qapp, 230)
        assert lb.is_fullscreen is True
        assert vw.parent() is orig_parent
        assert mp.play_calls == play_before
        assert mp.pause_calls == pause_before

        # Single-click on video stage commits play/pause after 180ms debounce
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonPress, pt, gpt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(vw, QMouseEvent(QEvent.MouseButtonRelease, pt, gpt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        assert mp.pause_calls == pause_before  # debounced!
        _wait_ms(qapp, 230)
        assert mp.pause_calls == pause_before + 1
        assert lb.is_fullscreen is True

        # Exit fullscreen with Esc, then 2nd Esc closes Lightbox
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        assert lb.is_fullscreen is False and closed_events == []
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        assert closed_events == [True]
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 3. M Mute, Z/X/C Expanded Rates & A 5-Mode Aspect Ratio Cycle
# ---------------------------------------------------------------------------

def test_mute_expanded_rates_and_5mode_aspect_cycle(qapp: QApplication, tmp_path: Path) -> None:
    lb, mp, ao, vw, _vid, _out_dir = _setup_video_lightbox(qapp, tmp_path)
    try:
        assert lb._rates == (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0)
        assert lb.playback_rate() == pytest.approx(1.0)

        # C increases through 1.25 -> 1.5 -> 2.0 -> 2.5 -> 3.0 (clamped)
        expected_up = [1.25, 1.5, 2.0, 2.5, 3.0, 3.0]
        for exp in expected_up:
            lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_C, Qt.NoModifier))
            assert mp.playbackRate() == pytest.approx(exp)
            assert lb._rate_btn.text() == f"{exp:g}x"

        # Z resets straight to 1.0x
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Z, Qt.NoModifier))
        assert mp.playbackRate() == pytest.approx(1.0)
        assert lb._rate_btn.text() == "1x"

        # X decreases through 0.75 -> 0.5 (clamped)
        for exp in (0.75, 0.5, 0.5):
            lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_X, Qt.NoModifier))
            assert mp.playbackRate() == pytest.approx(exp)
            assert lb._rate_btn.text() == f"{exp:g}x"

        # M toggles mute on & off with OSD
        assert not ao.isMuted()
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_M, Qt.NoModifier))
        assert ao.isMuted() is True
        assert lb._mute_btn.isChecked() is True
        assert lb._media_vol_lbl.text() == "0%"
        assert "静音" in lb._stage_osd.text()

        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_M, Qt.NoModifier))
        assert ao.isMuted() is False
        assert lb._mute_btn.isChecked() is False
        assert lb._media_vol_lbl.text() == "100%"

        # A cycles all 5 aspect ratio modes: 适应 -> 铺满裁切 -> 16:9 -> 4:3 -> 21:9 -> 适应
        seen_labels: list[str] = []
        for _ in range(5):
            lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_A, Qt.NoModifier))
            _flush(qapp, 2)
            seen_labels.append(lb.aspect_label())
            assert lb._aspect_btn.text() == lb.aspect_label()
            assert f"画面：{lb.aspect_label()}" == lb._stage_osd.text()
            if lb.aspect_label() in ("16:9", "4:3", "21:9"):
                assert vw.aspect_modes[-1] == Qt.IgnoreAspectRatio
                w_num, h_num = (int(x) for x in lb.aspect_label().split(":"))
                ratio = vw.width() / max(1.0, float(vw.height()))
                assert ratio == pytest.approx(w_num / h_num, rel=0.05)
            elif lb.aspect_label() == "铺满裁切":
                assert vw.aspect_modes[-1] == Qt.KeepAspectRatioByExpanding
            else:
                assert vw.aspect_modes[-1] == Qt.KeepAspectRatio
        assert seen_labels == ["铺满裁切", "16:9", "4:3", "21:9", "适应"]
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. Native-Frame S Screenshot -> Clipboard + <out_dir>/Screenshots/
# ---------------------------------------------------------------------------

def test_native_frame_s_screenshot_to_clipboard_and_screenshots_dir(qapp: QApplication, tmp_path: Path) -> None:
    native_img = QImage(1920, 1080, QImage.Format_RGB32)
    native_color = QColor(28, 144, 212)
    native_img.fill(native_color)

    lb, mp, _ao, _vw, vid, out_dir = _setup_video_lightbox(qapp, tmp_path, sink_image=native_img)
    try:
        captured_signals: list[str] = []
        lb.frame_captured.connect(captured_signals.append)

        # Press S -> captures native 1920x1080 frame to clipboard + <out_dir>/Screenshots/
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_S, Qt.NoModifier))
        _flush(qapp)
        assert len(captured_signals) == 1
        saved = Path(captured_signals[0])
        assert saved.is_file()
        assert saved.parent == out_dir / "Screenshots"
        # NEVER pollutes the video's source folder!
        assert list(vid.parent.glob("*.png")) == []
        assert not list((out_dir / "Screenshots").glob("*.tmp"))

        loaded_disk = QImage(str(saved))
        assert not loaded_disk.isNull()
        assert (loaded_disk.width(), loaded_disk.height()) == (1920, 1080)
        assert loaded_disk.pixelColor(400, 300) == native_color

        cb_img = QGuiApplication.clipboard().image()
        assert not cb_img.isNull()
        assert (cb_img.width(), cb_img.height()) == (1920, 1080)
        assert cb_img.pixelColor(400, 300) == native_color

        # Second S at exact same timestamp creates non-conflicting file without overwriting first
        lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_S, Qt.NoModifier))
        assert len(captured_signals) == 2
        saved2 = Path(captured_signals[1])
        assert saved2.is_file() and saved2 != saved and saved.is_file()

        # When videoSink frame is null, falls back cleanly to video stage grab (still -> Screenshots + clipboard)
        mp.videoSink().set_image(None)
        fallback_path = Path(lb.capture_current_frame())
        assert fallback_path.is_file()
        assert fallback_path.parent == out_dir / "Screenshots"
        assert list(vid.parent.glob("*.png")) == []
        assert not QGuiApplication.clipboard().image().isNull()
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 5. Autoplay Default & Deferred Resume Seek (LoadedMedia/BufferedMedia + dur > resume_ms + 1000)
# ---------------------------------------------------------------------------

def test_video_autoplay_default_and_deferred_resume_seek(qapp: QApplication, tmp_path: Path) -> None:
    # Default opening video item -> autoplay=True
    lb, mp, _ao, _vw, _vid, _out_dir = _setup_video_lightbox(
        qapp, tmp_path, autoplay=True, resume_ms=42_000, load_immediately=False
    )
    try:
        assert mp.play_calls == 1
        # MUST NOT seek immediately while status is LoadingMedia / dur == 0
        assert mp.seeks == []

        # Duration arrives while still LoadingMedia -> STILL deferred!
        mp.emit_duration(120_000)
        assert mp.seeks == []

        # LoadedMedia arrives with duration (120_000 > 42_000 + 1000) -> applies deferred seek!
        mp.emit_status("LoadedMedia")
        assert mp.seeks == [42_000]
        assert "00:42" in lb._stage_osd.text()
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)

    # Reverse signal ordering: LoadedMedia arrives BEFORE durationChanged
    lb2, mp2, _ao2, _vw2, _vid2, _out_dir2 = _setup_video_lightbox(
        qapp, tmp_path / "case2", autoplay=False, resume_ms=55_000, load_immediately=False
    )
    try:
        assert mp2.play_calls == 0
        mp2.emit_status("BufferedMedia")
        assert mp2.seeks == []  # duration still 0
        mp2.emit_duration(180_000)
        assert mp2.seeks == [55_000]
    finally:
        lb2.shutdown()
        lb2.close()
        lb2.deleteLater()
        _flush(qapp)

    # Guardrail: duration <= resume_ms + 1000 MUST NOT seek near/past EOF
    lb3, mp3, _ao3, _vw3, _vid3, _out_dir3 = _setup_video_lightbox(
        qapp, tmp_path / "case3", autoplay=True, resume_ms=30_000, load_immediately=False
    )
    try:
        mp3.emit_duration(31_000)  # exactly resume_ms + 1000 -> NOT > resume_ms + 1000
        mp3.emit_status("BufferedMedia")
        assert mp3.seeks == []

        # Strict > boundary (31_001 > 30_000 + 1000) DOES seek
        mp3.emit_duration(31_001)
        lb3.set_pending_resume_ms(30_000)
        assert mp3.seeks == [30_000]
    finally:
        lb3.shutdown()
        lb3.close()
        lb3.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 6. Lazy Backend (<50ms, 0 Eager QtMultimedia), WCAG >= 4.5:1 & Hygiene
# ---------------------------------------------------------------------------

def test_e04_lazy_backend_wcag_contrast_and_hygiene(qapp: QApplication, tmp_path: Path) -> None:
    src = (Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio" / "library_lightbox.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(src)
    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            is_bare_or_exc = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
            is_pass_only = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
            assert not (is_bare_or_exc and is_pass_only), f"Bare/silent except pass at L{node.lineno}"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not hex_pat.search(node.value), f"Hardcoded hex at L{node.lineno}: {node.value!r}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                tip = node.args[-1].value
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip > 20 chars at L{node.lineno}: {tip!r}"

    # Verify >= 4.5:1 WCAG contrast on stage OSD in obsidian & alabaster over both black & white video frames
    prev_theme = studio_theme.name
    osd = _LightboxStageOsd()
    try:
        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            osd.apply_theme()
            fg = osd.osd_text_color()
            fill = osd.osd_fill_color()
            for backdrop in (QColor(0, 0, 0), QColor(255, 255, 255)):
                assert contrast_ratio(fg, _composite_over(fill, backdrop)) >= 4.5, (
                    f"OSD contrast < 4.5 in {theme_name} over {backdrop.name()}"
                )
    finally:
        osd.shutdown()
        osd.close()
        osd.deleteLater()
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=True)
        _flush(qapp)

    # Fresh-subprocess check: <50ms init & zero eager QtMultimedia import
    probe = """
import json, sys, time
from PySide6.QtWidgets import QApplication
app = QApplication([])
from cozone.gui.studio.theme import studio_theme
studio_theme.apply("obsidian", app=app, reduced_motion=True)
from cozone.gui.studio.library_lightbox import LightboxOverlay
warm = LightboxOverlay(); warm.shutdown(); warm.close(); warm.deleteLater()
t0 = time.perf_counter()
lb = LightboxOverlay()
init_ms = (time.perf_counter() - t0) * 1000.0
res = {
    "init_ms": init_ms,
    "qtmm": "PySide6.QtMultimedia" in sys.modules,
    "qtmmw": "PySide6.QtMultimediaWidgets" in sys.modules,
    "mp_none": lb._mp is None,
}
lb.shutdown(); lb.close(); lb.deleteLater()
print(json.dumps(res))
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    data = json.loads([ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")][-1])
    assert data["qtmm"] is False and data["qtmmw"] is False and data["mp_none"] is True
    assert data["init_ms"] < 50.0, f"LightboxOverlay init took {data['init_ms']:.1f}ms"

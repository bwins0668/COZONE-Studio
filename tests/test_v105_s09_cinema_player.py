"""COZONE Studio v1.0.5 S09: Cinema Player teardown, atomic exports & PiP/Tools 4-theme adaptation.

Strictly offline: all filesystem/env state lives under ``tmp_path``.
"""
from __future__ import annotations

import errno
import json
import logging
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_subtitles import SubtitleCue, SubtitleTrack
from cozone.gui.studio.theme import STUDIO_THEMES, build_studio_palette, studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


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


class _FakeScreen:
    def __init__(self, rect: QRect, dpr: float = 1.0) -> None:
        self._rect = QRect(rect)
        self._dpr = float(dpr)

    def availableGeometry(self) -> QRect:  # noqa: N802
        return QRect(self._rect)

    def geometry(self) -> QRect:
        return QRect(self._rect)

    def devicePixelRatio(self) -> float:  # noqa: N802
        return self._dpr


class _FakeMediaPlayer(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)
    bufferProgressChanged = Signal(float)
    metaDataChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 12_000
        self.dur = 180_000
        self.rate = 1.0
        self.playing = True
        self.fail_on: set[str] = set()
        self.sources: list[str] = []

    def position(self) -> int:
        return self.pos

    def duration(self) -> int:
        return self.dur

    def setPosition(self, ms: int) -> None:  # noqa: N802
        if "setPosition" in self.fail_on:
            raise RuntimeError("seek backend failed")
        self.pos = int(ms)

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        if "setPlaybackRate" in self.fail_on:
            raise RuntimeError("rate backend failed")
        self.rate = float(rate)

    def setActiveAudioTrack(self, _idx: int) -> None:  # noqa: N802
        if "setActiveAudioTrack" in self.fail_on:
            raise RuntimeError("audio track failed")

    def setActiveSubtitleTrack(self, _idx: int) -> None:  # noqa: N802
        if "setActiveSubtitleTrack" in self.fail_on:
            raise RuntimeError("subtitle track failed")

    def play(self) -> None:
        if "play" in self.fail_on:
            raise RuntimeError("play backend failed")
        self.playing = True
        self.playbackStateChanged.emit(1)

    def pause(self) -> None:
        self.playing = False
        self.playbackStateChanged.emit(2)

    def stop(self) -> None:
        if "stop" in self.fail_on:
            raise RuntimeError("stop backend failed")
        self.playing = False

    def setSource(self, qurl) -> None:  # noqa: N802
        if "setSource" in self.fail_on:
            raise RuntimeError("setSource failed")
        self.sources.append(qurl.toString())

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


class _FakeHost:
    def __init__(self, out_dir: Path) -> None:
        self.s = SimpleNamespace(out_dir=str(out_dir), proxy_for=lambda *_a: "")


def _make_sample_image(width: int = 160, height: int = 90, color: str = "#336699") -> QImage:
    img = QImage(width, height, QImage.Format_ARGB32)
    img.fill(QColor(color))
    p = QPainter(img)
    p.setPen(QColor("#ffffff"))
    p.drawText(img.rect(), Qt.AlignCenter, "S09")
    p.end()
    return img


# ==============================================================================
# 1. Atomic temp-file + (st_dev, st_ino) non-overwrite + os.replace
# ==============================================================================
def test_atomic_write_helpers_temp_inode_identity_and_non_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cozone.gui.studio import player_tools as pt

    existing = tmp_path / "export.json"
    existing.write_text('{"origin": 1}', encoding="utf-8")
    st_before = os.stat(existing)
    orig_ident = (st_before.st_dev, st_before.st_ino)

    replaces: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replaces.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)

    # Non-overwrite mode MUST preserve existing file inode & contents and publish to sibling path via os.replace
    out_path = pt.atomic_write_text(existing, '{"origin": 2}', allow_overwrite=False)
    assert out_path != existing
    assert out_path.is_file()
    assert json.loads(out_path.read_text(encoding="utf-8")) == {"origin": 2}
    st_after = os.stat(existing)
    assert (st_after.st_dev, st_after.st_ino) == orig_ident
    assert existing.read_text(encoding="utf-8") == '{"origin": 1}'
    assert len(replaces) == 1
    assert replaces[0][1] == out_path
    assert not list(tmp_path.glob("*.tmp"))

    # Failed os.replace in overwrite mode MUST keep existing file intact & clean up temp file
    def fail_replace(src, dst):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        pt.atomic_write_text(existing, '{"origin": 3}', allow_overwrite=True)

    st_after_fail = os.stat(existing)
    assert (st_after_fail.st_dev, st_after_fail.st_ino) == orig_ident
    assert existing.read_text(encoding="utf-8") == '{"origin": 1}'
    assert not list(tmp_path.glob("*.tmp"))


def test_cinema_prefs_atomic_write_and_failure_feedback(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    player = CinemaPlayerWidget(_FakeHost(tmp_path))
    statuses: list[str] = []
    player.status_message.connect(statuses.append)
    try:
        prefs_dir = tmp_path / "prefs"
        player.set_prefs_dir(prefs_dir)
        prefs_file = prefs_dir / "cinema_player_prefs.json"

        replaces: list[tuple[Path, Path]] = []
        real_replace = os.replace

        def spy_replace(src, dst):
            replaces.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", spy_replace)
        player.set_auto_next(False, announce=False)
        assert prefs_file.is_file()
        assert json.loads(prefs_file.read_text(encoding="utf-8"))["auto_next"] is False
        assert any(dst == prefs_file for _src, dst in replaces)
        assert not list(prefs_dir.glob("*.tmp"))

        st_before = os.stat(prefs_file)
        orig_ident = (st_before.st_dev, st_before.st_ino)

        def fail_replace(src, dst):
            if Path(dst) == prefs_file:
                raise OSError(errno.EACCES, "locked")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", fail_replace)
        with caplog.at_level(logging.WARNING):
            player.set_auto_next(True, announce=False)

        st_after = os.stat(prefs_file)
        assert (st_after.st_dev, st_after.st_ino) == orig_ident
        assert json.loads(prefs_file.read_text(encoding="utf-8"))["auto_next"] is False
        assert any("E_PREFS_SAVE" in rec.getMessage() for rec in caplog.records)
        assert any("E_PREFS_SAVE" in msg or "保存播放偏好失败" in msg for msg in statuses)
        assert not list(prefs_dir.glob("*.tmp"))
    finally:
        player.shutdown()
        _flush_qt(qapp)


def test_bookmark_list_atomic_save_and_non_overwrite_export(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from cozone.gui.studio import player_tools as pt

    bm_file = tmp_path / pt.BOOKMARK_FILE
    marks = pt.BookmarkList()
    errors: list[tuple[str, str]] = []
    marks.io_error.connect(lambda code, detail: errors.append((code, detail)))
    try:
        marks._attach_file(bm_file)
        assert marks.add("movie-01", 15_000)
        assert bm_file.is_file()
        st_before = os.stat(bm_file)
        orig_ident = (st_before.st_dev, st_before.st_ino)

        real_replace = os.replace

        def fail_replace(src, dst):
            if Path(dst) == bm_file:
                raise OSError(errno.ENOSPC, "disk full")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", fail_replace)
        assert marks.add("movie-01", 45_000)
        st_after = os.stat(bm_file)
        assert (st_after.st_dev, st_after.st_ino) == orig_ident
        assert json.loads(bm_file.read_text(encoding="utf-8")) == {"movie-01": [15_000]}
        assert errors and errors[-1][0] == "E_BOOKMARKS_SAVE"
        assert not list(tmp_path.glob("*.tmp"))

        monkeypatch.setattr(os, "replace", real_replace)
        export_target = tmp_path / "bookmarks_export.json"
        export_target.write_text('{"keep": true}', encoding="utf-8")
        exp_st = os.stat(export_target)
        exported = marks.export_json(export_target, key="movie-01")
        assert exported != export_target
        assert exported.is_file()
        assert json.loads(exported.read_text(encoding="utf-8"))["movie-01"] == [15_000, 45_000]
        assert (os.stat(export_target).st_dev, os.stat(export_target).st_ino) == (exp_st.st_dev, exp_st.st_ino)
        assert export_target.read_text(encoding="utf-8") == '{"keep": true}'
    finally:
        marks.shutdown()


def test_screenshot_subtitle_and_contact_sheet_atomic_non_overwrite_exports(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    player = CinemaPlayerWidget(_FakeHost(tmp_path))
    statuses: list[str] = []
    player.status_message.connect(statuses.append)
    try:
        player._cur_item = CinemaItem(key="k-s09", title="测试影片", source_id="s1", source_name="S1")
        player._cur_episode = PlayEpisode(name="第1集", url="https://example.invalid/1.m3u8", index=0)
        fake_mp = _FakeMediaPlayer(player)
        player._mp = fake_mp
        player._video_widget = QWidget(player._stage_stack)
        player._stage_stack.addWidget(player._video_widget)

        sample1 = _make_sample_image(color="#224466")
        sample2 = _make_sample_image(color="#664422")
        frames = iter([sample1, sample2, sample1])

        class _FakeFrame:
            def __init__(self, im: QImage) -> None:
                self._im = im

            def isValid(self) -> bool:  # noqa: N802
                return True

            def toImage(self) -> QImage:  # noqa: N802
                return self._im

        class _FakeSink:
            def videoFrame(self):  # noqa: N802
                return _FakeFrame(next(frames))

        fake_mp.videoSink = lambda: _FakeSink()  # type: ignore[method-assign]
        monkeypatch.setattr(time, "time", lambda: 1_700_001_234.0)

        p1 = Path(player.capture_screenshot())
        assert p1.is_file() and p1.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        st1 = os.stat(p1)
        b1 = p1.read_bytes()

        # Second screenshot in the exact same second MUST NOT overwrite p1!
        p2 = Path(player.capture_screenshot())
        assert p2.is_file() and p2 != p1
        assert (os.stat(p1).st_dev, os.stat(p1).st_ino) == (st1.st_dev, st1.st_ino)
        assert p1.read_bytes() == b1
        assert p2.read_bytes() != b1
        assert not list(p1.parent.glob("*.tmp"))

        # Failed os.replace on screenshot MUST log E_SCREENSHOT_SAVE, surface UI feedback, and leave no orphan files
        real_replace = os.replace
        monkeypatch.setattr(os, "replace", lambda *_a: (_ for _ in ()).throw(OSError(errno.ENOSPC, "disk full")))
        with caplog.at_level(logging.WARNING):
            failed_shot = player.capture_screenshot()
        assert failed_shot == ""
        assert any("E_SCREENSHOT_SAVE" in rec.getMessage() for rec in caplog.records)
        assert any("E_SCREENSHOT_SAVE" in m or "保存截图失败" in m for m in statuses)
        assert not list(p1.parent.glob("*.tmp"))
        monkeypatch.setattr(os, "replace", real_replace)

        # Subtitle export: non-overwrite + atomic os.replace
        track = SubtitleTrack(
            [SubtitleCue(start_ms=1000, end_ms=3500, text="第一行字幕")],
            source_name="demo.srt",
        )
        player.set_subtitle_track(track, "demo.srt")
        sub_dest = tmp_path / "exports" / "demo.srt"
        sub_dest.parent.mkdir(parents=True, exist_ok=True)
        sub_dest.write_text("KEEP_OLD_SUB", encoding="utf-8")
        sub_st = os.stat(sub_dest)
        sub_out = Path(player.export_subtitle(sub_dest))
        assert sub_out.is_file() and sub_out != sub_dest
        assert "第一行字幕" in sub_out.read_text(encoding="utf-8")
        assert (os.stat(sub_dest).st_dev, os.stat(sub_dest).st_ino) == (sub_st.st_dev, sub_st.st_ino)
        assert sub_dest.read_text(encoding="utf-8") == "KEEP_OLD_SUB"

        # Contact sheet export: non-overwrite + atomic os.replace
        cs_dest = tmp_path / "exports" / "sheet.png"
        cs_dest.write_bytes(b"KEEP_OLD_SHEET")
        cs_st = os.stat(cs_dest)
        cs_out = Path(player.export_contact_sheet(cs_dest, frames=[sample1, sample2]))
        assert cs_out.is_file() and cs_out != cs_dest
        assert cs_out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert (os.stat(cs_dest).st_dev, os.stat(cs_dest).st_ino) == (cs_st.st_dev, cs_st.st_ino)
        assert cs_dest.read_bytes() == b"KEEP_OLD_SHEET"
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. Silent exception audit: diagnostic logging + actionable UI feedback
# ==============================================================================
def test_playback_subtitle_screenshot_errors_log_diag_and_surface_feedback(
    qapp: QApplication,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    player = CinemaPlayerWidget(_FakeHost(tmp_path))
    statuses: list[str] = []
    player.status_message.connect(statuses.append)
    try:
        fake_mp = _FakeMediaPlayer(player)
        fake_mp.fail_on.update({"setPosition", "setPlaybackRate", "setActiveAudioTrack", "setActiveSubtitleTrack", "play"})
        player._mp = fake_mp
        player._dur_ms = 120_000

        with caplog.at_level(logging.WARNING):
            player._jump_to_ms(45_000)
            assert "跳转" in player._last_osd_text and "失败" in player._last_osd_text
            assert any("E_PLAYBACK_SEEK" in m for m in statuses)

            player._apply_current_rate()
            assert "失败" in player._last_osd_text
            assert any("E_PLAYBACK_RATE" in m for m in statuses)

            player._select_audio_track(1, "英语")
            assert "失败" in player._last_osd_text
            assert any("E_AUDIO_TRACK_SELECT" in m for m in statuses)

            player._select_subtitle_track(0, "中字")
            assert "失败" in player._last_osd_text
            assert any("E_SUBTITLE_TRACK_SELECT" in m for m in statuses)

            fake_mp.playing = False
            player.stop_dlna_cast(resume_local=True)
            assert "已切回本机播放" not in player._last_osd_text
            assert any("E_DLNA_RESUME_LOCAL" in m for m in statuses)

        messages = [rec.getMessage() for rec in caplog.records]
        for code in (
            "E_PLAYBACK_SEEK",
            "E_PLAYBACK_RATE",
            "E_AUDIO_TRACK_SELECT",
            "E_SUBTITLE_TRACK_SELECT",
            "E_DLNA_RESUME_LOCAL",
        ):
            assert any(code in msg for msg in messages), f"Missing diagnostic log code {code}"
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. Idempotent shutdown() / closeEvent cleanup + shiboken6.isValid guards
# ==============================================================================
def test_cinema_player_shutdown_close_event_and_late_signals_safe(qapp: QApplication, tmp_path: Path):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    player = CinemaPlayerWidget(_FakeHost(tmp_path))
    fake_mp = _FakeMediaPlayer(player)
    player._mp = fake_mp
    fake_mp.positionChanged.connect(player._on_pos)
    fake_mp.durationChanged.connect(player._on_dur)
    fake_mp.playbackStateChanged.connect(player._on_state)
    fake_mp.errorOccurred.connect(player._on_error)

    for t in (
        player._save_timer,
        player._load_watchdog,
        player._stall_timer,
        player._fs_hide_timer,
        player._boost_hold_timer,
        player._vol_save_timer,
        player._record_timer,
        player._osd._hide_timer,
    ):
        t.start(5000)
    player.set_sleep_timer(15)
    assert player._sleep_timer._timer.isActive()

    # closeEvent runs idempotent shutdown chain
    player.close()
    qapp.processEvents()
    assert player._shut is True
    assert player._theme_bound is False

    # Calling shutdown again is strictly idempotent
    player.shutdown()
    player.shutdown()

    for t in (
        player._save_timer,
        player._load_watchdog,
        player._stall_timer,
        player._fs_hide_timer,
        player._boost_hold_timer,
        player._vol_save_timer,
        player._record_timer,
        player._osd._hide_timer,
        player._sleep_timer._timer,
    ):
        assert not t.isActive()

    # Late signals from media player / theme / workers MUST NOT crash or mutate state
    fake_mp.positionChanged.emit(99_000)
    fake_mp.durationChanged.emit(200_000)
    fake_mp.errorOccurred.emit(None, "late error")
    studio_theme.theme_changed.emit("alabaster")
    player.apply_theme()
    _flush_qt(qapp)


def test_pip_window_shutdown_close_event_and_deleted_player_guards(qapp: QApplication, tmp_path: Path):
    from cozone.gui.studio.pip_window import MiniPiPWindow, PipWindow

    assert PipWindow is MiniPiPWindow
    pip = PipWindow(None)
    closed_ws: list[str] = []
    pip.closed_by_user.connect(closed_ws.append)

    class _DummyPlayer(QWidget):
        playback_generation_changed = Signal(int)
        next_episode_requested = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.now_lbl = QLabel("测试片名", self)
            self._mp = _FakeMediaPlayer(self)

        def is_playing(self) -> bool:
            return True

        def video_sink(self):
            return None

    dummy = _DummyPlayer()
    try:
        pip.attach("cinema", dummy, "测试片名")
        assert pip.is_active is True

        # Trigger generation resync & next title sync, then delete the C++ player before timers flush
        dummy.playback_generation_changed.emit(1)
        pip._on_next()
        shiboken6.delete(dummy)
        dummy = None
        # Processing queued timers against deleted C++ player MUST NOT raise RuntimeError!
        qapp.processEvents()

        # closeEvent cleanly detaches and emits closed_by_user once
        pip.close()
        qapp.processEvents()
        assert pip.is_active is False
        assert closed_ws == ["cinema"]

        # Idempotent shutdown unbinds theme & screen signals and blocks re-attach
        pip.shutdown()
        pip.shutdown()
        assert pip._shut is True
        assert pip._theme_bound is False
        studio_theme.theme_changed.emit("paper")
        pip.apply_theme()
    finally:
        if dummy is not None and shiboken6.isValid(dummy):
            dummy.deleteLater()
        pip.shutdown()
        pip.deleteLater()
        _flush_qt(qapp)


def test_player_tools_idempotent_shutdown_and_shiboken_guards(qapp: QApplication):
    from cozone.gui.studio import player_tools as pt

    ab = pt.AbLoop(lambda _p: None)
    bm = pt.BookmarkList()
    stepper = pt.FrameStepper(lambda: None)
    xform = pt.FrameTransform(lambda: None)
    fired: list[int] = []
    sleeper = pt.SleepTimer(lambda: fired.append(1))
    panel = pt.PlayerToolsPanel(
        ab_loop=ab,
        bookmarks=bm,
        frame_transform=xform,
        sleep_timer=sleeper,
    )

    sleeper.set(10)
    assert sleeper._timer.isActive()
    panel.close()
    qapp.processEvents()
    panel.shutdown()
    panel.shutdown()
    assert panel._shut is True
    assert panel._theme_bound is False

    for tool in (ab, bm, stepper, xform, sleeper):
        tool.shutdown()
        tool.shutdown()
    assert not sleeper._timer.isActive()
    assert stepper.step(1) == -1
    assert bm.add("k", 1000) is False
    studio_theme.theme_changed.emit("midnight")
    panel.apply_theme()
    panel.deleteLater()
    _flush_qt(qapp)


# ==============================================================================
# 4. 4-Theme adaptation (>= 4.5:1 contrast) + PipWindow.clamp_to_available_screen()
# ==============================================================================
def test_pip_window_and_player_tools_4_theme_adaptation_and_wcag_contrast(qapp: QApplication):
    from cozone.gui.studio.pip_window import PipWindow
    from cozone.gui.studio.player_tools import PlayerToolsPanel, player_tools_theme_tokens

    # Source check: zero hardcoded hex colors in pip_window.py and player_tools.py
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    studio_dir = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    for fname in ("pip_window.py", "player_tools.py"):
        src = (studio_dir / fname).read_text(encoding="utf-8")
        assert not hex_re.search(src), f"Hardcoded hex color found in {fname}: {hex_re.findall(src)}"

    prev_theme = studio_theme.preference or studio_theme.name
    pip = PipWindow(None)
    panel = PlayerToolsPanel()
    try:
        assert pip._theme_bound is True
        assert panel._theme_bound is True

        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp)
            qapp.setPalette(build_studio_palette(th, accent_key=studio_theme.accent_key))
            qapp.processEvents()

            # PiP dynamic theme tokens & WCAG >= 4.5:1 contrast
            pip_toks = pip.theme_tokens()
            assert pip_toks["theme"] == th
            assert _wcag_contrast(pip_toks["title_fg"], pip_toks["hud_bg"]) >= 4.5, th
            assert _wcag_contrast(pip_toks["icon_fg"], pip_toks["hud_bg"]) >= 4.5, th
            assert _wcag_contrast(pip_toks["placeholder_fg"], pip_toks["canvas_bg"]) >= 4.5, th
            assert pip_toks["title_fg"].lower() in pip.title_lbl.styleSheet().lower()
            assert not pip.grab().isNull()

            # PlayerToolsPanel dynamic theme tokens & WCAG >= 4.5:1 contrast
            tool_toks = player_tools_theme_tokens()
            assert tool_toks["theme"] == th
            assert _wcag_contrast(tool_toks["text"], tool_toks["surface"]) >= 4.5, th
            assert _wcag_contrast(tool_toks["muted"], tool_toks["surface"]) >= 4.5, th
            assert _wcag_contrast(tool_toks["badge_fg"], tool_toks["badge_bg"]) >= 4.5, th
            assert tool_toks["surface"].lower() in panel.styleSheet().lower()
            assert not panel.grab().isNull()
    finally:
        pip.shutdown()
        panel.shutdown()
        pip.deleteLater()
        panel.deleteLater()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)


def test_pip_window_clamp_to_available_screen_unplug_and_dpi_changes(qapp: QApplication):
    from cozone.gui.studio.pip_window import PipWindow

    pip = PipWindow(None)
    try:
        # 1. Monitor unplug: PiP was on secondary monitor (x=2500, y=700), only 1920x1080 primary remains
        primary_100 = _FakeScreen(QRect(0, 0, 1920, 1080), dpr=1.0)
        pip.resize(420, 236)
        pip.move(2500, 700)
        clamped = pip.clamp_to_available_screen(screens=[primary_100], primary_screen=primary_100)
        assert primary_100.availableGeometry().contains(clamped)
        assert primary_100.availableGeometry().contains(pip.geometry())

        # 2. DPI changes: 100% -> 150% -> 200% -> compact 200% -> 100%
        pip.move(1480, 820)
        for rect, dpr in (
            (QRect(0, 0, 1280, 720), 1.5),
            (QRect(0, 0, 960, 540), 2.0),
            (QRect(0, 0, 360, 210), 2.0),
            (QRect(0, 0, 1920, 1080), 1.0),
        ):
            scr = _FakeScreen(rect, dpr=dpr)
            out = pip.clamp_to_available_screen(screens=[scr], primary_screen=scr)
            assert rect.contains(out), f"PiP {out} escaped {rect} at DPR {dpr}"
            assert rect.contains(pip.geometry()), f"Widget geometry {pip.geometry()} escaped {rect}"

        # 3. Left negative-coordinate monitor kept while attached, then clamped to primary upon unplug
        left_scr = _FakeScreen(QRect(-1920, 0, 1920, 1080), dpr=1.0)
        pip.resize(420, 236)
        pip.move(-600, 300)
        out_left = pip.clamp_to_available_screen(screens=[left_scr, primary_100], primary_screen=primary_100)
        assert left_scr.availableGeometry().contains(out_left)

        out_unplugged = pip.clamp_to_available_screen(screens=[primary_100], primary_screen=primary_100)
        assert primary_100.availableGeometry().contains(out_unplugged)
    finally:
        pip.shutdown()
        pip.deleteLater()
        _flush_qt(qapp)


def test_generate_4_theme_screenshots_for_s09(qapp: QApplication, tmp_path: Path):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget
    from cozone.gui.studio.pip_window import PipWindow
    from cozone.gui.studio.player_tools import PlayerToolsPanel

    shot_root = Path(os.environ.get("S09_SHOTS") or (tmp_path / "screens"))
    shot_root.mkdir(parents=True, exist_ok=True)
    prev_theme = studio_theme.preference or studio_theme.name

    host_win = QWidget()
    host_win.setObjectName("ogStudioRoot")
    root_lay = QVBoxLayout(host_win)
    root_lay.setContentsMargins(12, 12, 12, 12)
    root_lay.setSpacing(10)

    player = CinemaPlayerWidget(_FakeHost(tmp_path), host_win)
    player.now_lbl.setText("演示影片 · 第1集（线路一 · 1080P）")
    player.state_badge.setText("播放中")
    player._dur_ms = 240_000
    player.seek_slider.setRange(0, 240_000)
    player.seek_slider.setValue(84_000)
    player.time_lbl.setText("01:24 / 04:00")
    player._ab_loop.mark(30_000)
    player._ab_loop.mark(90_000)
    player._bookmarks.add("cinema:current", 45_000)
    player._bookmarks.add("cinema:current", 120_000)
    player._sync_slider_bookmarks()
    root_lay.addWidget(player, 1)

    bottom_row = QHBoxLayout()
    bottom_row.setSpacing(10)
    tools_panel = PlayerToolsPanel(
        ab_loop=player._ab_loop,
        bookmarks=player._bookmarks,
        frame_transform=player._frame_transform,
        sleep_timer=player._sleep_timer,
        parent=host_win,
    )
    bottom_row.addWidget(tools_panel, 1, Qt.AlignTop)

    pip_preview = PipWindow(host_win)
    pip_preview.setWindowFlags(Qt.Widget)
    pip_preview.setFixedSize(360, 202)
    pip_preview.set_title("小窗预览 · 第1集")
    bottom_row.addWidget(pip_preview, 0, Qt.AlignRight | Qt.AlignBottom)
    root_lay.addLayout(bottom_row)

    host_win.resize(1100, 680)
    host_win.show()
    try:
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp)
            qapp.setPalette(build_studio_palette(th, accent_key=studio_theme.accent_key))
            qapp.processEvents()
            out_png = shot_root / f"S09_{th}.png"
            assert host_win.grab().save(str(out_png), "PNG")
            assert out_png.is_file() and out_png.stat().st_size > 2048
    finally:
        pip_preview.shutdown()
        tools_panel.shutdown()
        player.shutdown()
        host_win.close()
        host_win.deleteLater()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)

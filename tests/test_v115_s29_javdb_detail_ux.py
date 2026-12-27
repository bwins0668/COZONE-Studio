"""COZONE Studio v1.1.5 S29 offline UX & invariant tests for JavDB player, detail panel, login & workspace.

100% offline: uses in-memory stubs, isolated tmp_path AppData, offscreen Qt rendering, zero network calls.
Covers:
1. Hard invariant: exact 10 visible buttons + hidden dbPlayerLogin inside JavdbPlayerWindow.tool_row.
2. JavdbPlayerWindow keyboard shortcuts (Space, Left/Right, Shift+Left/Right, F, Esc precedence) across focus targets.
3. Screen-clamped window geometry persistence across multi-monitor, disconnected monitor, fullscreen close & 150% HiDPI.
4. DbDetailPage 1-click magnet/link/code copy toast confirmation + instant local cache badge ("已本地缓存 · 本地直放")
   and direct local playback without remote API round-trips.
5. JavdbLoginDialog & JavdbSectionPage 150% HiDPI form/layout spacing & WCAG >= 4.5:1 across all 4 themes.
6. Zero #hex QSS, tooltips <= 20 non-whitespace chars, zero FORBIDDEN_DISCLOSURE_RE, zero top-level QtWebEngine,
   strict token redaction intact.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeyEvent
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from cozone.core import db_cache_manager, db_credentials, settings
from cozone.core.cinema_models import CinemaItem
from cozone.core.javdb_models import JavdbCatalogResult, JavdbPageState, JavdbStreamCandidate
from cozone.gui.studio import db_detail_sections as detail_sections
from cozone.gui.studio import javdb_login_dialog as login_mod
from cozone.gui.studio import javdb_player_window as player_mod
from cozone.gui.studio import javdb_web_bridge as bridge_mod
from cozone.gui.studio import javdb_workspace as ws_mod
from cozone.gui.studio.db_detail_page import DbDetailPage
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

REPO_ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)
HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")

OWNED_SOURCE_FILES: tuple[str, ...] = (
    "cozone/gui/studio/javdb_workspace.py",
    "cozone/gui/studio/javdb_player_window.py",
    "cozone/gui/studio/javdb_login_dialog.py",
    "cozone/gui/studio/db_detail_page.py",
    "cozone/gui/studio/db_detail_sections.py",
)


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
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    db_cache_manager.reset_shared_portal_cache_manager()
    detail_sections.FOLD_STATE.clear()
    try:
        yield app_root
    finally:
        db_cache_manager.reset_shared_portal_cache_manager()
        detail_sections.FOLD_STATE.clear()


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _wait_until(qapp: QApplication, pred, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(pred())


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


class _FakeMp(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 120_000
        self.dur = 3_600_000
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.PlayingState

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, min(self.dur, int(ms)))
        self.positionChanged.emit(self.pos)

    def duration(self) -> int:
        return self.dur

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

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _make_player_window(qapp: QApplication) -> player_mod.JavdbPlayerWindow:
    win = player_mod.JavdbPlayerWindow(lambda: None)

    def _play_episode(item, route, ep, *, resume_ms=0, headers=None, **_kw):
        if win.player._mp is None:
            win.player._mp = _FakeMp(win)
        win.player._cur_item = item
        win.player._cur_route = route
        win.player._cur_episode = ep
        win.player._playback_generation += 1
        win.player._dur_ms = win.player._mp.dur
        win.player._mp.pos = int(resume_ms if resume_ms else 120_000)
        win.player._mp.play()
        win.player.playback_generation_changed.emit(win.player._playback_generation)
        return True

    win.player.play_episode = _play_episode
    return win


def _sample_item(code: str = "DEMO-101", vid: str = "demo01") -> CinemaItem:
    return CinemaItem(
        key=f"demo:{vid}",
        title=f"{code} 离线样本影片",
        source_id="javdb",
        source_name="影库",
        vod_id=vid,
        remarks=f"{code} · 110 分钟",
        detail_url=f"https://portal.example.invalid/v/{vid}",
    )


def _sample_cand(idx: int = 1, quality: str = "1080p") -> JavdbStreamCandidate:
    return JavdbStreamCandidate(
        url=f"https://cdn.example.invalid/s29/{idx}/index.m3u8",
        label=f"线路 {idx}",
        kind="full",
        quality=quality,
    )


class _StubPortalApi:
    def __init__(self) -> None:
        self.closed = False
        self.token = ""
        self.device_uuid = ""
        self.play_calls: list[str] = []

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    def set_token(self, token: str) -> None:
        self.token = str(token or "")

    def clear_token(self) -> None:
        self.token = ""

    def set_device_uuid(self, du: str) -> None:
        self.device_uuid = str(du or "")

    def login(self, username: str, password: str):
        return ("tok-offline-s29", {"user": {"username": username}})

    def login_with_token(self, token: str):
        return (token.strip(), {"user": {"username": "demo_token_user"}})

    def latest_movies(self, **_kw):
        return {"current_page": 1, "movies": []}

    def movie_detail(self, movie_id: str, **_kw):
        code = "DEMO-101" if movie_id == "demo01" else "DEMO-102"
        return {
            "movie": {
                "id": movie_id,
                "number": code,
                "title": f"{code} 离线详页样本",
                "release_date": "2026-07-01",
                "duration": 115,
                "score": 4.8,
                "director_name": "林远航",
                "maker_name": "星图影业",
                "publisher_name": "晨光发行",
                "series_name": "深空纪录",
                "actors": [{"name": "沈清风"}],
                "tags": [{"name": "高清"}, {"name": "中文字幕"}],
                "summary": "用于离线详页交互验证的脱敏简介。",
                "can_play": True,
                "magnets_count": 1,
                "reviews_count": 0,
            }
        }

    def movie_magnets(self, _movie_id: str):
        return [
            {
                "name": "DEMO-101-1080P-SUB.mp4",
                "hash": "0123456789abcdef0123456789abcdef01234567",
                "size": 1820.0,
                "cnsub": True,
                "hd": True,
                "files_count": 2,
                "created_at": "2026-07-01",
                "magnet_uri": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                "pikpak_url": "https://cloud.example.invalid/share/demo-101",
            }
        ]

    def movie_reviews(self, _movie_id: str, page: int = 1, limit: int = 20):
        return []

    def related_lists(self, _movie_id: str):
        return []

    def play(self, movie_id: str, **_kw):
        self.play_calls.append(str(movie_id))
        return {"url": "https://cdn.example.invalid/s29/remote.m3u8"}


class _FakeCreds:
    def __init__(self, saved=None) -> None:
        self.saved = saved

    def load_credentials(self):
        return self.saved

    def save_credentials(self, username, password, *, device_uuid="", remember=True):
        self.saved = SimpleNamespace(
            username=username, password=password, device_uuid=device_uuid, remember=remember
        )
        return True

    def forget(self) -> bool:
        self.saved = None
        return True


class _FakePortalHost(QWidget):
    """Minimal dock host mirroring DbPortalOverlay's dock hooks for Esc-close verification."""

    def __init__(self) -> None:
        super().__init__()
        self._closing = False
        self.theater_stage = QWidget(self)
        self.attached: list[QWidget] = []
        self.detached: list[QWidget] = []
        self.fs_states: list[bool] = []

    def dock_player_window(self, win) -> bool:
        return win.dock_into_portal(self)

    def _attach_docked_widget(self, w: QWidget) -> None:
        self.attached.append(w)

    def _detach_docked_widget(self, w: QWidget) -> None:
        self.detached.append(w)

    def _set_docked_fullscreen(self, entering: bool) -> None:
        self.fs_states.append(bool(entering))


# ==============================================================================
# 1. Hard Invariant: JavdbPlayerWindow.tool_row
# ==============================================================================


def test_player_tool_row_hard_invariant_exact_10_visible_plus_hidden_login(qapp: QApplication) -> None:
    win = _make_player_window(qapp)
    try:
        assert win.play(_sample_item(), [_sample_cand(1), _sample_cand(2, "720p")], headers_for=lambda _u: {}) is True
        win.resize(720, 480)
        win.show()
        qapp.processEvents()

        expected = {
            "dbPlayerAb",
            "dbPlayerStep",
            "dbPlayerStepBack",
            "dbPlayerRotate",
            "dbPlayerMirror",
            "dbPlayerSleep",
            "dbPlayerRemember",
            "dbPlayerOnTop",
            "dbPlayerHelp",
            "dbPlayerPanel",
            "dbPlayerLogin",
        }
        all_btns = win.tool_row.findChildren(QPushButton)
        assert {b.objectName() for b in all_btns} == expected
        assert win.login_btn.isHidden() is True

        visible_btns = [b for b in all_btns if not b.isHidden()]
        assert len(visible_btns) == 10
        ys = [b.geometry().y() for b in visible_btns]
        assert max(ys) - min(ys) <= 4
        for btn in visible_btns:
            assert win.tool_row.rect().contains(btn.geometry()), f"{btn.objectName()} clipped"
            assert len(re.sub(r"\s+", "", btn.toolTip())) <= 20
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. JavdbPlayerWindow Keyboard Shortcuts (Space, Left/Right, F, Esc)
# ==============================================================================


def test_player_keyboard_shortcuts_space_seek_fullscreen_and_escape_precedence(qapp: QApplication) -> None:
    win = _make_player_window(qapp)
    portal = _FakePortalHost()
    try:
        assert win.play(_sample_item(), [_sample_cand(1)], headers_for=lambda _u: {}) is True
        win.resize(1120, 680)
        win.show()
        qapp.processEvents()
        mp = win.player._mp
        assert mp is not None

        # Test Space / Left / Right / Shift+Left / Shift+Right / F across win, win.player, and win.panel
        for target in (win, win.player, win.panel):
            mp.play()
            mp.setPosition(120_000)
            qapp.processEvents()

            # Space pauses once, then resumes once (no double-toggle)
            QTest.keyClick(target, Qt.Key_Space)
            qapp.processEvents()
            assert win.player.is_playing() is False
            QTest.keyClick(target, Qt.Key_Space)
            qapp.processEvents()
            assert win.player.is_playing() is True

            # Auto-repeat Space is ignored without flicker
            rep = QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier, " ", True, 1)
            QApplication.sendEvent(target, rep)
            assert rep.isAccepted() is True
            assert win.player.is_playing() is True

            # Left seeks -5s; Right seeks +5s (v1.4.0 unified player arrow step)
            QTest.keyClick(target, Qt.Key_Left)
            qapp.processEvents()
            assert mp.position() == 115_000

            QTest.keyClick(target, Qt.Key_Right)
            qapp.processEvents()
            assert mp.position() == 120_000

            # Shift+Left / Shift+Right seek -3s / +3s
            QTest.keyClick(target, Qt.Key_Left, Qt.ShiftModifier)
            qapp.processEvents()
            assert mp.position() == 117_000
            QTest.keyClick(target, Qt.Key_Right, Qt.ShiftModifier)
            qapp.processEvents()
            assert mp.position() == 120_000

            # F toggles fullscreen ON then OFF cleanly
            assert win._fullscreen is False
            QTest.keyClick(target, Qt.Key_F)
            qapp.processEvents()
            assert win._fullscreen is True
            QTest.keyClick(target, Qt.Key_F)
            qapp.processEvents()
            assert win._fullscreen is False

        # Esc precedence: help card -> exit fullscreen -> standalone stays open
        QTest.keyClick(win, Qt.Key_F)
        qapp.processEvents()
        assert win._fullscreen is True
        win.help_card.toggle()
        assert win.help_card.isVisible() is True

        # Esc closes help card first while remaining fullscreen
        QTest.keyClick(win.player, Qt.Key_Escape)
        qapp.processEvents()
        assert win.help_card.isVisible() is False
        assert win._fullscreen is True

        # Second Esc exits fullscreen
        QTest.keyClick(win.player, Qt.Key_Escape)
        qapp.processEvents()
        assert win._fullscreen is False
        assert win.isVisible() is True

        # Third Esc on standalone window keeps standalone window open
        QTest.keyClick(win, Qt.Key_Escape)
        qapp.processEvents()
        assert win.isVisible() is True and win._item is not None

        # Docked in portal: Esc closes docked player
        portal.resize(1120, 680)
        portal.show()
        assert win.dock_into_portal(portal) is True
        qapp.processEvents()
        assert win.is_docked_in_portal is True
        closed_hits: list[int] = []
        win.closed.connect(lambda: closed_hits.append(1))
        QTest.keyClick(win.player, Qt.Key_Escape)
        qapp.processEvents()
        assert closed_hits == [1]
        assert win.isVisible() is False
    finally:
        win.shutdown()
        portal.close()
        portal.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 3. Screen-Clamped Window Geometry Persistence
# ==============================================================================


def test_player_screen_clamped_geometry_persistence_across_monitors_and_hidpi(
    qapp: QApplication,
    _isolated_offline_env: Path,
) -> None:
    # 1. Pure multi-monitor & 150% HiDPI logical screen clamping
    hidpi_primary = QRect(0, 0, 1280, 680)
    left_secondary = QRect(-1920, 0, 1920, 1040)

    # Disconnected monitor rect -> recentered & clamped onto primary 150% HiDPI screen
    clamped_off = player_mod.clamp_window_rect_to_screens(
        QRect(4200, 1800, 1600, 960),
        [hidpi_primary],
        fallback_rect=hidpi_primary,
        min_size=player_mod.MIN_SIZE,
    )
    assert hidpi_primary.contains(clamped_off)
    assert clamped_off.size() == QSize(1280, 680)

    # Connected negative-coordinate secondary monitor stays on secondary monitor
    clamped_sec = player_mod.clamp_window_rect_to_screens(
        QRect(-1700, 120, 1000, 640),
        [hidpi_primary, left_secondary],
        fallback_rect=hidpi_primary,
        min_size=player_mod.MIN_SIZE,
    )
    assert left_secondary.contains(clamped_sec)
    assert clamped_sec.left() == -1700

    # Partially off-screen window gets pulled fully inside primary screen
    clamped_partial = player_mod.clamp_window_rect_to_screens(
        QRect(-180, -90, 860, 540),
        [hidpi_primary],
        fallback_rect=hidpi_primary,
        min_size=player_mod.MIN_SIZE,
    )
    assert hidpi_primary.contains(clamped_partial)
    assert clamped_partial.size() == QSize(860, 540)

    # 2. Live QSettings round-trip: offscreen move + fullscreen close preserve normal clamped rect
    win1 = _make_player_window(qapp)
    win2 = None
    win3 = None
    try:
        assert win1.play(_sample_item("HMN-916", "hmn916"), [_sample_cand(1)], headers_for=lambda _u: {}) is True
        win1.resize(760, 520)
        qapp.processEvents()
        # Enter fullscreen and close directly from fullscreen -> normal pre-fullscreen size persists!
        win1.player.toggle_fullscreen()
        qapp.processEvents()
        assert win1._fullscreen is True
        win1.close()
        qapp.processEvents()

        win2 = _make_player_window(qapp)
        avail_rects, _fb = win2._available_screen_rects()
        assert any(sr.contains(win2.geometry()) for sr in avail_rects), f"not clamped: {win2.geometry()} vs {avail_rects}"
        assert (win2.width(), win2.height()) == (760, 520)
        assert win2.isFullScreen() is False

        # Corrupt/disconnected geometry_rect fallback clamps cleanly inside active screen
        st = player_mod.JavdbPlayerWindow._ui_settings()
        st.remove(player_mod._GEOMETRY_KEY)
        st.setValue(player_mod._GEOMETRY_RECT_KEY, "9999,7777,2600,1800")
        st.sync()

        win3 = _make_player_window(qapp)
        avail_rects3, _fb3 = win3._available_screen_rects()
        assert any(sr.contains(win3.geometry()) for sr in avail_rects3), (
            f"fallback rect not clamped: {win3.geometry()} vs {avail_rects3}"
        )

        # Privacy guarantee: ui_state.ini never contains movie code or title
        ini_text = Path(st.fileName()).read_text(encoding="utf-8", errors="replace")
        assert "HMN-916" not in ini_text
        assert "离线样本" not in ini_text
    finally:
        for w in (win1, win2, win3):
            if w is not None:
                w.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. DbDetailPage 1-Click Magnet/Link/Number Copy Toast Confirmation
# ==============================================================================


def test_detail_page_one_click_copy_toast_for_magnet_pikpak_and_number(qapp: QApplication) -> None:
    orig_pref = studio_theme._pref
    client = _StubPortalApi()
    page = DbDetailPage(client, "demo01")
    toasts: list[str] = []
    page.copy_toast_shown.connect(toasts.append)
    try:
        page.resize(520, 760)
        page.show()
        assert _wait_until(qapp, lambda: page.state == "content" and bool(page.findChildren(QFrame, "dbDetailMagnetItem")))
        qapp.processEvents()

        cb = QApplication.clipboard()
        cb.setText("")

        # 1. Magnet copy button -> clipboard + button confirmation + floating toast
        copy_btn = page.findChild(QPushButton, "dbDetailCopyBtn")
        assert copy_btn is not None
        QTest.mouseClick(copy_btn, Qt.LeftButton)
        qapp.processEvents()
        assert cb.text() == "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        assert copy_btn.text() == "已复制 ✓"
        assert copy_btn.property("copied") is True
        assert page._toast.isVisible() is True
        assert page._toast.last_message == "已复制磁力链接"
        assert toasts[-1] == "已复制磁力链接"
        assert page.rect().contains(page._toast.geometry())

        # Check toast WCAG contrast across all 4 themes
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            page._toast.flash("已复制磁力链接", level="ok")
            qapp.processEvents()
            bg, fg, ratio = _sample_widget_contrast(page, page._toast)
            assert ratio >= 4.5, f"[{theme_name}] copy toast contrast {ratio:.2f} < 4.5 ({bg.name()} vs {fg.name()})"

        # 2. PikPak chip 1-click copy -> clipboard + toast
        pk_chip = page.findChild(QLabel, "dbDetailChipPikpak")
        assert pk_chip is not None
        QTest.mouseClick(pk_chip, Qt.LeftButton)
        qapp.processEvents()
        assert cb.text() == "https://cloud.example.invalid/share/demo-101"
        assert page._toast.last_message == "已复制网盘链接"
        assert toasts[-1] == "已复制网盘链接"

        # 3. Topbar number 1-click copy -> clipboard + toast
        num_lbl = page.findChild(QLabel, "dbDetailNumber")
        assert num_lbl is not None and num_lbl.text() == "DEMO-101"
        QTest.mouseClick(num_lbl, Qt.LeftButton)
        qapp.processEvents()
        assert cb.text() == "DEMO-101"
        assert page._toast.last_message == "已复制番号 DEMO-101"

        # 4. Object-name & anti-slop invariants
        reused = {"studioSegmentBox", "seg_all", "seg_cnsub", "seg_hd"}
        bad_names = [
            w.objectName()
            for w in page.findChildren(QWidget)
            if w.objectName() and not w.objectName().startswith("qt_") and w.objectName() not in reused
            and not w.objectName().startswith("dbDetail")
        ]
        assert bad_names == []
        assert page.findChildren(QGraphicsDropShadowEffect) == []

        # 5. Shutdown leaves zero active timers
        page.shutdown()
        qapp.processEvents()
        active_tmrs = [t for t in page.findChildren(QTimer) if t.isActive()]
        assert active_tmrs == []
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        studio_theme.apply(orig_pref, app=qapp)
        _flush_qt(qapp)


# ==============================================================================
# 5. Instant Local Cache Badge ("已本地缓存 · 本地直放") & Direct Local Play
# ==============================================================================


def test_detail_page_instant_local_cache_badge_and_workspace_direct_play(
    qapp: QApplication,
    _isolated_offline_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_pref = studio_theme._pref
    monkeypatch.setattr(bridge_mod, "webengine_available", lambda: False)
    stub_api = _StubPortalApi()
    monkeypatch.setattr(ws_mod, "JavdbApiClient", lambda proxy_getter=None: stub_api)
    monkeypatch.setattr(ws_mod, "JavdbCredentialStore", _FakeCreds)

    # Seed a verified non-empty cached mp4 file inside PortalCacheManager for demo01
    cached_mp4 = _isolated_offline_env / "portal_cache" / "demo01.mp4"
    cached_mp4.parent.mkdir(parents=True, exist_ok=True)
    cached_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 512)

    mgr = db_cache_manager.shared_portal_cache_manager()
    task_id = "javdb:javdb:demo01"
    mgr._tasks[task_id] = db_cache_manager.PortalCacheTask(
        task_id=task_id,
        section_key="javdb",
        source_key="javdb",
        item_id="demo01",
        title="DEMO-101",
        kind="video",
        status="completed",
        output_path=str(cached_mp4),
    )

    page = ws_mod.JavdbSectionPage()
    ctrl = page._controller
    opened_local: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        ctrl,
        "open_cached_item",
        lambda src, mid, out_p: (opened_local.append((src, mid, out_p)), True)[1],
    )
    try:
        page.resize(980, 640)
        page.show()
        qapp.processEvents()

        item_cached = _sample_item("DEMO-101", "demo01")
        item_uncached = _sample_item("DEMO-102", "demo02")
        ctrl.cinema_stage.apply_catalog_result(
            JavdbCatalogResult(state=JavdbPageState.OK, items=(item_cached, item_uncached), authenticated=True)
        )

        # Opening cached item shows instant badge even before network detail completes
        ctrl.cinema_stage.item_selected.emit(item_cached)
        detail = page._detail_page
        assert detail is not None
        assert detail.is_locally_cached is True
        assert detail.local_cache_path == str(cached_mp4)
        assert _wait_until(qapp, lambda: detail.state == "content")
        qapp.processEvents()

        badge = detail.findChild(QLabel, "dbDetailCacheBadge")
        assert badge is not None
        assert badge.isVisible() is True
        assert badge.text() == detail_sections.LOCAL_CACHE_BADGE_TEXT == "已本地缓存 · 本地直放"
        assert detail._play_btn.text() == "本地直放"
        assert detail._play_btn.isEnabled() is True

        # Verify WCAG AA >= 4.5:1 for the local cache badge across all 4 themes
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            bg, fg, ratio = _sample_widget_contrast(detail, badge)
            assert ratio >= 4.5, f"[{theme_name}] cache badge contrast {ratio:.2f} < 4.5 ({bg.name()} vs {fg.name()})"

        # Clicking Play plays the local file immediately with ZERO remote api.play() calls
        QTest.mouseClick(detail._play_btn, Qt.LeftButton)
        qapp.processEvents()
        assert opened_local == [("javdb", "demo01", str(cached_mp4))]
        assert stub_api.play_calls == []

        # Clicking the badge itself also triggers instant local playback
        QTest.mouseClick(badge, Qt.LeftButton)
        qapp.processEvents()
        assert len(opened_local) == 2

        # Clearing cache path hides badge & reverts play button label
        assert detail.set_local_cache_path(None) is False
        assert badge.isVisible() is False
        assert detail._play_btn.text() == "在线播放"

        # Uncached item keeps badge hidden
        ctrl.cinema_stage.item_selected.emit(item_uncached)
        detail2 = page._detail_page
        assert detail2 is not None
        assert detail2.is_locally_cached is False
        assert _wait_until(qapp, lambda: detail2.state == "content")
        qapp.processEvents()
        assert detail2.local_cache_badge.isVisible() is False
        assert detail2._play_btn.text() == "在线播放"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        studio_theme.apply(orig_pref, app=qapp)
        _flush_qt(qapp)


# ==============================================================================
# 6. 150% HiDPI Form Spacing & 4-Theme WCAG Contrast (Login Dialog & Workspace)
# ==============================================================================


def test_login_dialog_and_workspace_150_hidpi_spacing_and_four_themes_wcag(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_pref = studio_theme._pref
    orig_scale = getattr(studio_theme, "scale_pct", 100)
    monkeypatch.setattr(bridge_mod, "webengine_available", lambda: False)
    stub_api = _StubPortalApi()
    monkeypatch.setattr(ws_mod, "JavdbApiClient", lambda proxy_getter=None: stub_api)
    monkeypatch.setattr(ws_mod, "JavdbCredentialStore", _FakeCreds)

    saved = SimpleNamespace(username="demo_member", password="pw-offline-sample", remember=True, device_uuid="du-1")
    dlg = login_mod.JavdbLoginDialog(client=stub_api, creds=_FakeCreds(saved=saved))
    page = ws_mod.JavdbSectionPage()
    try:
        # 100% baseline metrics (1.0x DPR, 100% UI scale)
        monkeypatch.setattr(dlg, "devicePixelRatioF", lambda: 1.0)
        monkeypatch.setattr(page, "devicePixelRatioF", lambda: 1.0)
        studio_theme.apply("obsidian", app=qapp, scale=100)
        dlg.apply_theme()
        page.apply_theme()
        qapp.processEvents()

        h_sp_100 = dlg._card_form.horizontalSpacing()
        v_sp_100 = dlg._card_form.verticalSpacing()
        edit_h_100 = dlg.username_edit.minimumHeight()
        ws_sp_100 = page._root_layout.spacing()
        ws_m_100 = page._root_layout.contentsMargins().left()

        # 150% HiDPI scaling (1.5x DPR + 120% Studio UI scale) across all 4 themes
        monkeypatch.setattr(dlg, "devicePixelRatioF", lambda: 1.5)
        monkeypatch.setattr(page, "devicePixelRatioF", lambda: 1.5)
        dlg.resize(620, 560)
        dlg.show()
        dlg._show_feedback("验证提示：请核对输入信息")
        page.resize(1280, 760)
        page.show()
        qapp.processEvents()

        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp, scale=120)
            qapp.processEvents()

            # Form & workspace spacing scaled cleanly for 150% HiDPI
            assert dlg._card_form.horizontalSpacing() > h_sp_100
            assert dlg._card_form.verticalSpacing() > v_sp_100
            assert dlg.username_edit.minimumHeight() > edit_h_100
            assert dlg._card_form.labelAlignment() & Qt.AlignmentFlag.AlignVCenter
            assert dlg._token_form.labelAlignment() & Qt.AlignmentFlag.AlignVCenter
            assert page._root_layout.spacing() > ws_sp_100
            assert page._root_layout.contentsMargins().left() > ws_m_100

            assert studio_theme.token("bg") in dlg.styleSheet()
            assert studio_theme.token("bg") in page.styleSheet()

            for name in (
                "javdbModePasswordBtn",
                "javdbModeTokenBtn",
                "javdbModeCookieBtn",
                "javdbSavedHint",
                "javdbAccountFeedback",
                "javdbConfirmAccountLogin",
                "javdbCancelAccountLogin",
                "javdbLoginFootnote",
            ):
                child = dlg.findChild(QWidget, name)
                assert child is not None and child.isVisible(), f"[{theme_name}] {name} hidden at 150% HiDPI"
                bg, fg, ratio = _sample_widget_contrast(dlg, child)
                assert ratio >= 4.5, (
                    f"[{theme_name}] 150% HiDPI login {name} contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )

            # Tooltip <= 20 non-whitespace chars & zero disclosure hits
            for w in dlg.findChildren(QWidget):
                if isinstance(w, (QLabel, QPushButton, QCheckBox, QLineEdit)):
                    for val in (w.text(), w.toolTip(), w.accessibleName()):
                        assert not FORBIDDEN_DISCLOSURE_RE.search(val or ""), f"disclosure in {w.objectName()}: {val!r}"
                tip = w.toolTip()
                if tip:
                    assert len(re.sub(r"\s+", "", tip)) <= 20, f"tooltip > 20 chars: {tip!r}"
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        page.shutdown()
        page.close()
        page.deleteLater()
        studio_theme.apply(orig_pref, app=qapp, scale=orig_scale)
        _flush_qt(qapp)


# ==============================================================================
# 7. Static Hygiene: Zero #hex QSS, Zero Top-Level QtWebEngine, Strict Redaction
# ==============================================================================


def test_static_hygiene_zero_hex_zero_webengine_and_token_redaction(qapp: QApplication) -> None:
    # 1. Zero hardcoded #hex color literals in all 5 owned source files
    for rel in OWNED_SOURCE_FILES:
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        hits = HEX_COLOR_RE.findall(src)
        assert hits == [], f"Hardcoded #hex color found in {rel}: {hits}"

    # 2. Zero top-level QtWebEngine imports in a fresh subprocess
    script = (
        "import sys\n"
        "import cozone.gui.studio.db_detail_sections\n"
        "import cozone.gui.studio.db_detail_page\n"
        "import cozone.gui.studio.javdb_login_dialog\n"
        "import cozone.gui.studio.javdb_player_window\n"
        "import cozone.gui.studio.javdb_workspace\n"
        "assert 'PySide6.QtWebEngineCore' not in sys.modules\n"
        "assert 'PySide6.QtWebEngineWidgets' not in sys.modules\n"
        "print('S29-LAZY-OK')\n"
    )
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert "S29-LAZY-OK" in proc.stdout.decode("utf-8", "replace")

    # 3. DetailToastPill and err_text strictly redact tokens/cookies/JWTs
    secret_tok = "TOK_S29_SECRET_8899"
    secret_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1MSJ9.SigSecretS29"
    redacted_err = detail_sections.err_text(f"RuntimeError: token={secret_tok} jwt={secret_jwt}")
    assert secret_tok not in redacted_err and secret_jwt not in redacted_err
    assert "[REDACTED]" in redacted_err

    host = QWidget()
    toast = detail_sections.DetailToastPill(host)
    try:
        toast.flash(f"复制成功 token={secret_tok} cookie=_jdb_session=SESS_S29_XYZ")
        assert secret_tok not in toast.last_message
        assert "SESS_S29_XYZ" not in toast.last_message
        assert "[REDACTED]" in toast.last_message
    finally:
        toast.shutdown()
        host.close()
        host.deleteLater()
        _flush_qt(qapp)

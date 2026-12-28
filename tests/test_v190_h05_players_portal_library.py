"""COZONE Studio v1.9.0 H05 regression suite: Players, Portal lazy loading, Comic & Library lifecycle.

Covers:
1. ``_SubtitleOverlay.set_cue`` O(1) ``_last_geometry_sig`` short-circuit (eliminating 20-60Hz HWND
   ``SetWindowPos``/DWM thrashing when cue text & host rect are unchanged) and ``hide()`` / ``clear()`` reset.
2. ``CinemaPlayerWindow`` & ``JavdbPlayerWindow`` ``QEvent.WindowStateChange`` minimize handling:
   hiding floating ``Qt.Tool`` overlays (while preserving active ``MiniPiPWindow``) and stopping
   chrome / paused-state idle repeating timers, cleanly restoring visibility & timers when unminimized.
3. ``MiniPiPWindow.apply_theme()`` (``_applied_theme_sig``) and
   ``JavdbPlayerHost._apply_player_frame_style()`` (``_applied_frame_style_sig``) stylesheet deduplication.
4. ``vhub_player_bridge.py`` lazy imports of ``JavdbPlayerWindow`` and ``download_online_subtitle`` via
   module ``__getattr__`` (``globals()``-first for seamless ``monkeypatch.setattr`` compatibility).
5. ``ComicSection`` lazy ``reader`` ``@property`` (with setter support and ``if self._reader is not None:``
   guards across ``flush()`` / ``on_leave()`` / ``hideEvent()`` / ``on_section_shutdown()`` / ``shutdown()``)
   plus 256-entry bounded ``OrderedDict`` ``_preload_failed``.
6. ``StudioLibraryModel`` true LRU ``OrderedDict`` ``_pix`` (``move_to_end`` on hit), 1,024-entry bounded
   ``OrderedDict`` ``_failed`` & ``_ffmpeg_retried``, and ``invalidate_exists_cache`` clearing.
7. Qt receiver-bound ``QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, ..., Qt.QueuedConnection)``
   and ``release(worker)``-first post-destruction safety across all 6 sites:
   ``library_model.py`` (x2), ``page_library.py``, ``javdb_cinema_stage.py``, ``db_detail_sections.py``,
   and ``vhub_widgets.py``.
"""
from __future__ import annotations

import ast
from collections import OrderedDict
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtGui import QColor, QHideEvent, QImage
from PySide6.QtWidgets import QApplication, QLabel, QWidget
import pytest
import shiboken6

from cozone.core import settings as _settings
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_subtitles import SubtitleCue, SubtitleTrack
from cozone.core.comic_models import Chapter, ComicItem, ComicPage
from cozone.core.comic_store import ComicStore
from cozone.core.javdb_models import JavdbCatalogResult, JavdbPageState
from cozone.gui import qthreads
from cozone.gui.qthreads import FnWorker
from cozone.gui.studio.cinema_player import _SubtitleOverlay
from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow
import cozone.gui.studio.comic_section as comic_section_mod
from cozone.gui.studio.comic_section import _MAX_PRELOAD_FAILED, ComicSection
import cozone.gui.studio.db_detail_sections as db_detail_sections_mod
from cozone.gui.studio.db_detail_sections import MemImages
import cozone.gui.studio.javdb_cinema_stage as javdb_stage_mod
from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage
from cozone.gui.studio.javdb_player_host import JavdbPlayerHost
from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow
import cozone.gui.studio.library_model as library_model_mod
from cozone.gui.studio.library_model import (
    _FAILED_THUMB_MAX,
    _FFMPEG_RETRIED_MAX,
    _PIX_CACHE_MAX,
    StudioLibraryModel,
)
import cozone.gui.studio.page_library as page_library_mod
from cozone.gui.studio.page_library import LibraryPage
from cozone.gui.studio.pip_window import MiniPiPWindow
from cozone.gui.studio.theme import studio_theme
import cozone.gui.studio.vhub_player_bridge as vhub_bridge_mod
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge
import cozone.gui.studio.vhub_widgets as vhub_widgets_mod
from cozone.gui.studio.vhub_widgets import VhubSourceDrawer
from cozone.gui.thumbs import ThumbLoader
from tools import privacy_gate

REPO_ROOT = Path(__file__).resolve().parents[1]

OWNED_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_player_window.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "javdb_player_window.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "javdb_player_host.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "pip_window.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "vhub_player_bridge.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "comic_section.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "page_library.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "library_model.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "javdb_cinema_stage.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "db_detail_sections.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "vhub_widgets.py",
    Path(__file__).resolve(),
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    studio_theme.apply(
        "obsidian",
        app=app,
        accent="cobalt",
        density="comfortable",
        scale=100,
        reduced_motion=True,
    )
    return app


def _flush_qt(rounds: int = 6) -> None:
    app = QApplication.instance()
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if app is not None:
            app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _wait_until(pred, *, timeout_s: float = 4.0) -> bool:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if pred():
            return True
        time.sleep(0.008)
    if app is not None:
        app.processEvents()
    return bool(pred())


def _stub_cinema_host(tmp_path: Path) -> SimpleNamespace:
    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    s = _settings.Settings(out_dir=str(out_dir))
    return SimpleNamespace(s=s)


# ---------------------------------------------------------------------------
# 0. Static Hygiene, Privacy Gate & AST Contract Verification
# ---------------------------------------------------------------------------


def test_h05_static_privacy_and_ast_contracts() -> None:
    needles = privacy_gate.words()
    for path in OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}"
        if needles:
            assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), (
                f"privacy_gate hit in {path.name}"
            )

    # Verify vhub_player_bridge.py has zero module-top-level eager imports of JavdbPlayerWindow / cinema_subtitles
    bridge_tree = ast.parse(
        (REPO_ROOT / "cozone" / "gui" / "studio" / "vhub_player_bridge.py").read_text(encoding="utf-8")
    )
    for node in bridge_tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "javdb_player_window" not in node.module
            assert "cinema_subtitles" not in node.module

    # Verify all 5 worker-owning modules contain SIGNAL("done(PyObject,PyObject)") receiver-bound QObject.connect
    expected_counts = {
        "library_model.py": 2,
        "page_library.py": 1,
        "javdb_cinema_stage.py": 1,
        "db_detail_sections.py": 1,
        "vhub_widgets.py": 1,
    }
    for fname, min_count in expected_counts.items():
        src = (REPO_ROOT / "cozone" / "gui" / "studio" / fname).read_text(encoding="utf-8")
        assert src.count('SIGNAL("done(PyObject,PyObject)")') >= min_count, (
            f"{fname} missing receiver-bound SIGNAL('done(PyObject,PyObject)')"
        )


# ---------------------------------------------------------------------------
# 1A. _SubtitleOverlay.set_cue O(1) _last_geometry_sig Short-Circuit
# ---------------------------------------------------------------------------


def test_h05_subtitle_overlay_geometry_sig_short_circuit_and_reset(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_win = QWidget()
    host_win.resize(960, 540)
    anchor = QWidget(host_win)
    anchor.setGeometry(0, 0, 960, 540)
    host_win.show()
    _flush_qt()

    overlay = _SubtitleOverlay(anchor)
    try:
        monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
        move_calls = 0
        resize_calls = 0
        raise_calls = 0
        orig_move = overlay.move
        orig_resize = overlay.resize
        orig_raise = overlay.raise_

        def _spy_move(*args):
            nonlocal move_calls
            move_calls += 1
            return orig_move(*args)

        def _spy_resize(*args):
            nonlocal resize_calls
            resize_calls += 1
            return orig_resize(*args)

        def _spy_raise():
            nonlocal raise_calls
            raise_calls += 1
            return orig_raise()

        monkeypatch.setattr(overlay, "move", _spy_move)
        monkeypatch.setattr(overlay, "resize", _spy_resize)
        monkeypatch.setattr(overlay, "raise_", _spy_raise)

        # Initial cue applies layout/move/show once and caches _last_geometry_sig
        overlay.set_cue(anchor, "第一句字幕")
        assert overlay.isVisible() is True
        assert overlay._last_geometry_sig is not None
        assert move_calls == 1
        assert resize_calls == 1
        assert raise_calls == 1

        # 60 consecutive 60Hz ticks with identical cue text & anchor geometry must do 0 HWND calls
        for _ in range(60):
            overlay.set_cue(anchor, "第一句字幕")
        assert move_calls == 1
        assert resize_calls == 1
        assert raise_calls == 1

        # Changing cue text updates once, then short-circuits again
        overlay.set_cue(anchor, "第二句字幕")
        assert move_calls == 2
        assert resize_calls == 2
        overlay.set_cue(anchor, "第二句字幕")
        assert move_calls == 2

        # Changing host anchor size invalidates sig and repositions once
        anchor.resize(1280, 720)
        overlay.set_cue(anchor, "第二句字幕")
        assert move_calls == 3
        overlay.set_cue(anchor, "第二句字幕")
        assert move_calls == 3

        # hide() resets _last_geometry_sig = None so next set_cue re-shows & repositions
        overlay.hide()
        assert overlay._last_geometry_sig is None
        assert overlay.isVisible() is False
        overlay.set_cue(anchor, "第二句字幕")
        assert overlay.isVisible() is True
        assert overlay._last_geometry_sig is not None
        assert move_calls == 4

        # clear() resets _last_geometry_sig = None as well
        overlay.clear()
        assert overlay._last_geometry_sig is None
        overlay.set_cue(anchor, "第二句字幕")
        assert overlay._last_geometry_sig is not None
        assert move_calls == 5
    finally:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        overlay.shutdown()
        overlay.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush_qt()


# ---------------------------------------------------------------------------
# 1B. Minimized CinemaPlayerWindow & JavdbPlayerWindow Qt.Tool & Idle Timers
# ---------------------------------------------------------------------------


def test_h05_cinema_player_window_minimize_suspends_tool_overlays_and_timers(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app_cfg")
    host = _stub_cinema_host(tmp_path)
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "win_state")
    extra_tool = QLabel("HUD Tool", win.player)
    extra_tool.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint)
    try:
        win.show()
        _flush_qt()

        # Arm subtitle track + floating Qt.Tool overlays + repeating/chrome timers
        track = SubtitleTrack([SubtitleCue(0, 30_000, "最小化前字幕")], source_name="demo.srt")
        win.player._sub_track = track
        monkeypatch.setattr(win.player, "current_position_ms", lambda: 5_000)
        monkeypatch.setattr(win.player, "is_playing", lambda: True)
        win.player._user_paused_or_stopped = False

        sub = win.player._subtitle_overlay
        sub.set_cue(win.player._stage_stack, "最小化前字幕")
        sub.show()
        win.player._osd.show()
        win.player._osd._hide_timer.start(1200)
        win.player._scrub_bubble_popup.show()
        extra_tool.show()

        win.player._save_timer.start()
        win.player._stall_timer.start(1000)
        win.player._fs_hide_timer.start(2600)
        win.player.set_sleep_timer(15)
        assert win.player._sleep_timer._timer.isActive() is True

        # Transition to minimized
        win.setWindowState(Qt.WindowMinimized)
        _flush_qt()
        assert win.isMinimized() is True
        assert sub.isHidden() is True
        assert win.player._osd.isHidden() is True
        assert win.player._osd._hide_timer.isActive() is False
        assert win.player._scrub_bubble_popup.isHidden() is True
        assert extra_tool.isHidden() is True
        assert win.player._save_timer.isActive() is False
        assert win.player._stall_timer.isActive() is False
        assert win.player._fs_hide_timer.isActive() is False
        assert win.player._sleep_timer._timer.isActive() is False

        # Restore from minimized while playing -> timers and persistent overlays restore
        win.setWindowState(Qt.WindowNoState)
        _flush_qt()
        assert win.isMinimized() is False
        assert sub.isHidden() is False
        assert sub.text() == "最小化前字幕"
        assert extra_tool.isHidden() is False
        assert win.player._save_timer.isActive() is True
        assert win.player._stall_timer.isActive() is True
        assert win.player._sleep_timer._timer.isActive() is True

        # Paused-state minimize -> paused repeating save/stall timers stay stopped on unminimize
        monkeypatch.setattr(win.player, "is_playing", lambda: False)
        win.player._user_paused_or_stopped = True
        win.player._save_timer.start()
        win.setWindowState(Qt.WindowMinimized)
        _flush_qt()
        assert win.player._save_timer.isActive() is False
        win.setWindowState(Qt.WindowNoState)
        _flush_qt()
        assert win.player._save_timer.isActive() is False
        assert win.player._sleep_timer._timer.isActive() is True
    finally:
        extra_tool.hide()
        extra_tool.deleteLater()
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt()


def test_h05_javdb_player_window_minimize_hides_tools_keeps_pip_and_stops_timers(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app_cfg")
    win = JavdbPlayerWindow(lambda: None)
    extra_hud = QLabel("Portal Tool HUD", win)
    extra_hud.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint)
    pip = MiniPiPWindow(None)
    try:
        win.show()
        _flush_qt()
        win._pip = pip
        pip.show()

        monkeypatch.setattr(win, "_is_media_playing", lambda: True)
        monkeypatch.setattr(win.player, "is_playing", lambda: True)
        win.player._user_paused_or_stopped = False

        sub = win.player._subtitle_overlay
        sub.set_cue(win.player._stage_stack, "门户播放字幕")
        sub.show()
        win.player._osd.show()
        win.player._osd._hide_timer.start(1200)
        extra_hud.show()

        win._controls_idle_timer.start(3000)
        win.player._fs_hide_timer.start(2600)
        win.player._save_timer.start()
        win.sleep.set(20)
        assert win.sleep._timer.isActive() is True

        # Minimize window -> Qt.Tool overlays hide, timers stop, standalone MiniPiPWindow stays visible!
        win.setWindowState(Qt.WindowMinimized)
        _flush_qt()
        assert win.isMinimized() is True
        assert sub.isHidden() is True
        assert win.player._osd.isHidden() is True
        assert extra_hud.isHidden() is True
        assert pip.isHidden() is False
        assert win._controls_idle_timer.isActive() is False
        assert win.player._fs_hide_timer.isActive() is False
        assert win.player._save_timer.isActive() is False
        assert win.sleep._timer.isActive() is False

        # Unminimize -> subtitle, tool HUD, controls idle timer, save timer, and sleep timer restore
        win.setWindowState(Qt.WindowNoState)
        _flush_qt()
        assert win.isMinimized() is False
        assert sub.isHidden() is False
        assert sub.text() == "门户播放字幕"
        assert extra_hud.isHidden() is False
        assert win._controls_idle_timer.isActive() is True
        assert win.player._save_timer.isActive() is True
        assert win.sleep._timer.isActive() is True
    finally:
        win._pip = None
        pip.shutdown()
        pip.close()
        pip.deleteLater()
        extra_hud.hide()
        extra_hud.deleteLater()
        win.shutdown()
        _flush_qt()


# ---------------------------------------------------------------------------
# 1C. MiniPiPWindow & JavdbPlayerHost Theme / Style Signature Deduplication
# ---------------------------------------------------------------------------


def test_h05_pip_window_and_javdb_host_style_signature_dedup(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app_cfg")
    prev_theme = studio_theme.name
    pip = MiniPiPWindow(None)
    host_embedded = JavdbPlayerHost(lambda: None, standalone=False)
    host_standalone = JavdbPlayerHost(lambda: None, standalone=True)
    try:
        assert pip._applied_theme_sig is not None
        assert host_embedded._applied_frame_style_sig is not None
        assert host_standalone._applied_frame_style_sig == ("standalone",)

        pip_qss_calls = 0
        orig_pip_set = pip._top_hud.setStyleSheet

        def _spy_pip_qss(qss: str) -> None:
            nonlocal pip_qss_calls
            pip_qss_calls += 1
            orig_pip_set(qss)

        monkeypatch.setattr(pip._top_hud, "setStyleSheet", _spy_pip_qss)

        emb_qss_calls = 0
        orig_emb_set = host_embedded._player_frame.setStyleSheet

        def _spy_emb_qss(qss: str) -> None:
            nonlocal emb_qss_calls
            emb_qss_calls += 1
            orig_emb_set(qss)

        monkeypatch.setattr(host_embedded._player_frame, "setStyleSheet", _spy_emb_qss)

        sa_qss_calls = 0
        orig_sa_set = host_standalone._player_frame.setStyleSheet

        def _spy_sa_qss(qss: str) -> None:
            nonlocal sa_qss_calls
            sa_qss_calls += 1
            orig_sa_set(qss)

        monkeypatch.setattr(host_standalone._player_frame, "setStyleSheet", _spy_sa_qss)

        # Redundant calls with unchanged theme/state must invoke setStyleSheet 0 times
        for _ in range(5):
            pip.apply_theme()
            host_embedded._apply_player_frame_style()
            host_standalone._apply_player_frame_style()
        assert pip_qss_calls == 0
        assert emb_qss_calls == 0
        assert sa_qss_calls == 0

        # Switching theme updates MiniPiPWindow & embedded host once; standalone frame style stays deduped
        target_theme = "alabaster" if prev_theme != "alabaster" else "obsidian"
        studio_theme.apply(target_theme, app=qapp, reduced_motion=True)
        _flush_qt()
        assert pip_qss_calls == 1
        assert emb_qss_calls == 1
        assert sa_qss_calls == 0

        # Repeated calls under new theme also short-circuit to 0
        pip.apply_theme()
        host_embedded._apply_player_frame_style()
        assert pip_qss_calls == 1
        assert emb_qss_calls == 1

        # Toggling fullscreen on JavdbPlayerHost changes signature and updates once
        host_embedded._in_fullscreen = True
        host_embedded._apply_player_frame_style()
        assert emb_qss_calls == 2
        host_embedded._apply_player_frame_style()
        assert emb_qss_calls == 2
    finally:
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=True)
        pip.shutdown()
        pip.deleteLater()
        host_embedded.shutdown()
        host_embedded.deleteLater()
        host_standalone.shutdown()
        host_standalone.deleteLater()
        _flush_qt()


# ---------------------------------------------------------------------------
# 2A. vhub_player_bridge Lazy Imports & monkeypatch.setattr Compatibility
# ---------------------------------------------------------------------------


def test_h05_vhub_player_bridge_cold_import_lazy_and_monkeypatch_compatible(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sb = tmp_path / "sb_probe"
    for sub in ("a", "l", "h", "t"):
        (sb / sub).mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "APPDATA": str(sb / "a"),
            "LOCALAPPDATA": str(sb / "l"),
            "USERPROFILE": str(sb / "h"),
            "HOME": str(sb / "h"),
            "TEMP": str(sb / "t"),
            "TMP": str(sb / "t"),
            "COZONE_DATA_DIR": str(sb / "a" / "COZONE"),
            "OMNIGRAB_DATA_DIR": str(sb / "a" / "OmniGrab"),
            "QT_QPA_PLATFORM": "offscreen",
            "PYTHONPATH": str(REPO_ROOT),
        }
    )
    probe = (
        "import json, sys\n"
        "from PySide6.QtWidgets import QApplication\n"
        "app = QApplication([])\n"
        "import cozone.gui.studio.vhub_player_bridge as vb\n"
        "targets = ['cozone.gui.studio.javdb_player_window', 'cozone.core.cinema_subtitles']\n"
        "after_import = [m for m in targets if m in sys.modules]\n"
        "bridge = vb.VhubPlayerBridge()\n"
        "after_init = [m for m in targets if m in sys.modules]\n"
        "cls_ok = vb.JavdbPlayerWindow.__name__ == 'JavdbPlayerWindow'\n"
        "sub_ok = callable(vb.download_online_subtitle)\n"
        "bridge.shutdown()\n"
        "print(json.dumps({'after_import': after_import, 'after_init': after_init, "
        "'cls_ok': cls_ok, 'sub_ok': sub_ok}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["after_import"] == [], f"Eager import on module load: {payload['after_import']}"
    assert payload["after_init"] == [], f"Eager import on VhubPlayerBridge(): {payload['after_init']}"
    assert payload["cls_ok"] is True
    assert payload["sub_ok"] is True

    with pytest.raises(AttributeError):
        _ = vhub_bridge_mod.__getattr__("_nonexistent_v190_h05_attr_")

    # Verify globals()-first monkeypatch.setattr compatibility for both lazy exports
    created_windows: list[Any] = []
    sub_fetch_calls: list[tuple[str, str]] = []

    class _FakeSignal:
        def connect(self, *_a, **_kw) -> None:
            return None

    class _FakePlayerWindow:
        def __init__(self, proxy_getter, parent_window=None) -> None:
            self.proxy_getter = proxy_getter
            self.parent_window = parent_window
            self.resolve_requested = _FakeSignal()
            self.closed = _FakeSignal()
            self.cache_requested = _FakeSignal()
            created_windows.append(self)

        def shutdown(self) -> None:
            return None

    def _fake_download_sub(url: str, *, source_name: str = "", proxy: str | None = None):
        del proxy
        sub_fetch_calls.append((url, source_name))
        return SubtitleTrack([SubtitleCue(0, 2000, "测试")], source_name=source_name or "sub.srt")

    monkeypatch.setattr(vhub_bridge_mod, "JavdbPlayerWindow", _FakePlayerWindow)
    monkeypatch.setattr(vhub_bridge_mod, "download_online_subtitle", _fake_download_sub)

    bridge = VhubPlayerBridge()
    try:
        win = bridge._ensure_window()
        assert isinstance(win, _FakePlayerWindow)
        assert len(created_windows) == 1
        res_track = bridge._subtitle_fetcher("https://sub.example.invalid/zh.srt", source_name="中文")
        assert isinstance(res_track, SubtitleTrack)
        assert sub_fetch_calls == [("https://sub.example.invalid/zh.srt", "中文")]
    finally:
        bridge.shutdown()
        _flush_qt()


# ---------------------------------------------------------------------------
# 2B. ComicSection Lazy reader @property & Bounded 256-Cap _preload_failed
# ---------------------------------------------------------------------------


class _StubComicSource:
    key = "webtoon"
    title = "WEBTOON"
    reading = "strip"
    right_to_left = False

    def browse(self, *_a, **_kw) -> ComicPage:
        return ComicPage([], False)

    def search(self, *_a, **_kw) -> ComicPage:
        return ComicPage([], False)

    def chapters(self, *_a, **_kw):
        return SimpleNamespace(chapters=[Chapter("ch-1", "第 1 话")], page=1, has_next=False)

    def pages(self, *_a, **_kw):
        return []

    def close(self) -> None:
        return None


def test_h05_comic_section_lazy_reader_property_and_bounded_preload_failed(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader_constructions = 0
    orig_reader_cls = comic_section_mod.ComicReader

    class _CountedReader(orig_reader_cls):
        def __init__(self, *args, **kwargs):
            nonlocal reader_constructions
            reader_constructions += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(comic_section_mod, "ComicReader", _CountedReader)
    store = ComicStore(tmp_path / "comic.db")
    stub = _StubComicSource()
    sec = ComicSection(
        store=store,
        online=stub,
        webtoon=stub,
        extra_sources={},
    )
    try:
        # Cold mount + browse/detail/flush/hide/leave lifecycle must NOT construct ComicReader
        assert sec._reader is None
        assert reader_constructions == 0
        assert sec.stack.count() == 2

        sec.flush()
        sec.on_leave()
        sec.hideEvent(QHideEvent())
        sec._clear_preload()
        sec.refresh_cache_badges()
        assert sec.handle_escape() is False
        sec._open_item(ComicItem("webtoon", "b-1", "测试漫画"), read=False)
        _wait_until(lambda: sec._worker is None)
        assert sec._reader is None
        assert reader_constructions == 0

        # Bounded 256-entry OrderedDict _preload_failed with oldest eviction
        assert isinstance(sec._preload_failed, OrderedDict)
        assert _MAX_PRELOAD_FAILED == 256
        for idx in range(300):
            sec._mark_preload_failed(("webtoon", f"ch-{idx}"))
        assert len(sec._preload_failed) == 256
        assert ("webtoon", "ch-0") not in sec._preload_failed
        assert ("webtoon", "ch-43") not in sec._preload_failed
        assert ("webtoon", "ch-44") in sec._preload_failed
        assert ("webtoon", "ch-299") in sec._preload_failed

        # Accessing sec.reader lazily constructs & mounts ComicReader once
        rdr = sec.reader
        assert isinstance(rdr, _CountedReader)
        assert sec._reader is rdr
        assert reader_constructions == 1
        assert sec.stack.indexOf(rdr) == 2

        # Attribute assignment setter compatibility (sec.reader = custom_stub)
        flushed: list[str] = []
        shut_calls: list[str] = []
        custom_reader = SimpleNamespace(
            flush=lambda: flushed.append("flushed"),
            shutdown=lambda: shut_calls.append("shut"),
            _hide_jump_popup=lambda: None,
            set_next_chapter_prefetch=lambda *_a, **_kw: None,
        )
        sec.reader = custom_reader  # type: ignore[assignment]
        assert sec.reader is custom_reader
        sec.flush()
        assert flushed == ["flushed"]
        sec.on_section_shutdown()
        assert shut_calls == ["shut"]
        rdr.shutdown()
        rdr.deleteLater()
    finally:
        sec.shutdown()
        sec.deleteLater()
        store.close()
        _flush_qt()

    # Also verify cold shutdown without ever touching sec.reader constructs 0 ComicReader instances
    reader_constructions = 0
    store2 = ComicStore(tmp_path / "comic2.db")
    sec2 = ComicSection(store=store2, online=stub, webtoon=stub, extra_sources={})
    sec2.on_section_shutdown()
    assert sec2._reader is None
    assert reader_constructions == 0
    sec2.deleteLater()
    store2.close()
    _flush_qt()


# ---------------------------------------------------------------------------
# 3A. StudioLibraryModel True LRU _pix & 1,024-Cap _failed / _ffmpeg_retried
# ---------------------------------------------------------------------------


def test_h05_library_model_true_lru_pix_and_bounded_failed_retried(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    loader = ThumbLoader(parent=None, long_side=220)
    model = StudioLibraryModel(loader)
    try:
        assert isinstance(model._pix, OrderedDict)
        assert isinstance(model._failed, OrderedDict)
        assert isinstance(model._ffmpeg_retried, OrderedDict)
        assert _PIX_CACHE_MAX == 500
        assert _FAILED_THUMB_MAX == 1024
        assert _FFMPEG_RETRIED_MAX == 1024

        rows = [{"id": i, "caption": f"item-{i}", "first_file": ""} for i in range(1, 505)]
        model.reset_rows(rows)

        img = QImage(16, 16, QImage.Format.Format_ARGB32)
        img.fill(QColor(40, 80, 120))

        # Populate 500 thumbnails ("1".."500")
        for i in range(1, 501):
            model._ingest_one_thumb(str(i), img)
        assert len(model._pix) == 500
        assert next(iter(model._pix)) == "1"

        # Cache hit on "1" via DecorationRole MUST move "1" to MRU end so "2" becomes oldest
        hit_pm = model.data(model.index(0, 0), Qt.DecorationRole)
        assert hit_pm is not None
        assert next(iter(model._pix)) == "2"

        # Ingesting "501" evicts LRU "2", preserving recently accessed "1"
        model._ingest_one_thumb("501", img)
        assert len(model._pix) == 500
        assert "1" in model._pix
        assert "2" not in model._pix
        assert "2" not in model._pix_loaded_at
        assert "501" in model._pix

        # Cap _failed and _ffmpeg_retried at 1,024 entries (OrderedDict oldest eviction)
        for idx in range(1100):
            model._mark_thumb_failed(f"f-{idx}")
            model._mark_ffmpeg_retried(f"r-{idx}")
        assert len(model._failed) == 1024
        assert len(model._ffmpeg_retried) == 1024
        assert "f-0" not in model._failed and "f-75" not in model._failed
        assert "f-76" in model._failed and "f-1099" in model._failed
        assert "r-0" not in model._ffmpeg_retried and "r-75" not in model._ffmpeg_retried
        assert "r-76" in model._ffmpeg_retried and "r-1099" in model._ffmpeg_retried

        # invalidate_exists_cache clears _failed and _ffmpeg_retried (both partial & full)
        model.invalidate_exists_cache([str(tmp_path / "sample.mp4")])
        assert len(model._failed) == 0
        assert len(model._ffmpeg_retried) == 0

        model._mark_thumb_failed("f-again")
        model._mark_ffmpeg_retried("r-again")
        model.invalidate_exists_cache()
        assert len(model._failed) == 0
        assert len(model._ffmpeg_retried) == 0
    finally:
        model.shutdown()
        loader.shutdown()
        model.deleteLater()
        loader.deleteLater()
        _flush_qt()


# ---------------------------------------------------------------------------
# 3B. Post-Destruction release(worker) Safety Across All 6 Sites
# ---------------------------------------------------------------------------


def _make_finished_worker() -> FnWorker:
    wk = FnWorker(lambda _stop: "ok")
    wk.start()
    wk.wait(2000)
    return wk


def test_h05_post_destruction_release_safety_library_model_two_sites(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Site 1 & Site 2: StudioLibraryModel._dispatch_exists_probe_batch & _maybe_start_ffmpeg_fallback
    vid_file = tmp_path / "clip.mp4"
    vid_file.write_bytes(b"00")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"00")

    exists_started = threading.Event()
    exists_gate = threading.Event()
    fb_started = threading.Event()
    fb_gate = threading.Event()

    orig_exists = os.path.exists

    def _gated_exists(p):
        if str(p) == str(vid_file):
            exists_started.set()
            exists_gate.wait(timeout=2.0)
        return orig_exists(p)

    def _gated_extract(*_a, **_kw):
        fb_started.set()
        fb_gate.wait(timeout=2.0)
        return None

    monkeypatch.setattr(library_model_mod.os.path, "exists", _gated_exists)
    monkeypatch.setattr(library_model_mod, "extract_video_thumbnail_ffmpeg", _gated_extract)

    loader = ThumbLoader(parent=None, long_side=220)
    model = StudioLibraryModel(loader)
    model._ffmpeg_exe = str(fake_ffmpeg)
    model.reset_rows([{"id": 1, "caption": "clip", "first_file": str(vid_file), "files": [str(vid_file)]}])

    model._exists_queue[str(vid_file)] = None
    model._dispatch_exists_probe_batch()
    assert exists_started.wait(timeout=2.0)

    assert model._maybe_start_ffmpeg_fallback("1") is True
    assert fb_started.wait(timeout=2.0)

    dead_model = model
    model.deleteLater()
    _flush_qt(8)
    assert shiboken6.isValid(dead_model) is False

    exists_gate.set()
    fb_gate.set()
    assert qthreads.wait_orphans(3000)
    _flush_qt(6)

    # Direct post-destruction handler calls MUST call release(worker) FIRST before shiboken6.isValid short-circuit
    released: list[FnWorker] = []
    orig_release = library_model_mod.release
    monkeypatch.setattr(library_model_mod, "release", lambda wk: (released.append(wk), orig_release(wk))[1])

    wk1 = _make_finished_worker()
    wk2 = _make_finished_worker()
    StudioLibraryModel._on_exists_probe_done(dead_model, [str(vid_file)], [(str(vid_file), True)], wk1)
    StudioLibraryModel._on_fallback_thumb_done(dead_model, "1", None, wk2, 0)
    assert released == [wk1, wk2]

    loader.shutdown()
    loader.deleteLater()
    _flush_qt()


def test_h05_post_destruction_release_safety_page_library(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Site 3: LibraryPage._start_async_query / _on_async_query_done
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setattr(page_library_mod, "app_dir", lambda: tmp_path / "app_cfg")

    query_started = threading.Event()
    query_gate = threading.Event()

    class _SlowLib:
        def platform_options(self, **_kw):
            query_started.set()
            query_gate.wait(timeout=2.0)
            return []

        def all_tags(self, **_kw):
            return []

        def search(self, **_kw):
            return []

        def count(self, **_kw):
            return 0

        def stats(self):
            return {"items": 0}

        def count_new(self):
            return 0

        def close(self) -> None:
            return None

    class _StubLibHost(QObject):
        library_changed = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.s = _settings.Settings(out_dir=str(tmp_path / "out"))
            self._lib_problem = ""
            self.toasts: list[str] = []

    host = _StubLibHost()
    page = LibraryPage(host)
    monkeypatch.setattr(LibraryPage, "lib", property(lambda _self: _SlowLib()))
    page.refresh_async(populate_combos=True)
    assert query_started.wait(timeout=2.0)

    dead_page = page
    page._pos_flusher.close()
    page._thumbs.shutdown()
    page.model.shutdown()
    page.deleteLater()
    _flush_qt(8)
    assert shiboken6.isValid(dead_page) is False

    query_gate.set()
    assert qthreads.wait_orphans(3000)
    _flush_qt(6)

    released: list[FnWorker] = []
    orig_release = page_library_mod.release
    monkeypatch.setattr(page_library_mod, "release", lambda wk: (released.append(wk), orig_release(wk))[1])

    wk = _make_finished_worker()
    LibraryPage._on_async_query_done(dead_page, dead_page._query_gen, wk, ([], 0, {}, 0, [], []), None)
    assert released == [wk]
    _flush_qt()


def test_h05_post_destruction_release_safety_javdb_stage_detail_and_vhub_drawer(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app_cfg")

    # Site 4: JavdbCinemaStage._pump_poster_queue / _on_poster_worker_done
    poster_started = threading.Event()
    poster_gate = threading.Event()

    def _gated_poster_fetch(_url: str) -> bytes:
        poster_started.set()
        poster_gate.wait(timeout=2.0)
        return b""

    stage = JavdbCinemaStage(poster_fetcher=_gated_poster_fetch)
    item = CinemaItem(
        key="DEMO-001",
        title="DEMO-001 Sample",
        source_id="javdb",
        source_name="JavDB",
        poster_url="https://img.example.invalid/demo001.jpg",
    )
    stage.apply_catalog_result(JavdbCatalogResult(state=JavdbPageState.OK, items=(item,), has_next_page=False))
    stage._request_poster(item.poster_url)
    assert poster_started.wait(timeout=2.0)

    dead_stage = stage
    stage.loading_skeleton.shutdown()
    stage.deleteLater()
    _flush_qt(8)
    assert shiboken6.isValid(dead_stage) is False

    poster_gate.set()
    assert qthreads.wait_orphans(3000)
    _flush_qt(6)

    stage_released: list[FnWorker] = []
    orig_stage_rel = javdb_stage_mod.release
    monkeypatch.setattr(javdb_stage_mod, "release", lambda wk: (stage_released.append(wk), orig_stage_rel(wk))[1])
    wk_stage = _make_finished_worker()
    JavdbCinemaStage._on_poster_worker_done(
        dead_stage, None, None, wk_stage, item.poster_url, 1.0, dead_stage._poster_gen
    )
    assert stage_released == [wk_stage]

    # Site 5: MemImages._pump / _on_worker_done (db_detail_sections.py)
    mem_started = threading.Event()
    mem_gate = threading.Event()

    def _gated_mem_fetch(_url: str) -> bytes:
        mem_started.set()
        mem_gate.wait(timeout=2.0)
        return b""

    mem = MemImages(fetcher=_gated_mem_fetch)
    mem.request("https://img.example.invalid/still1.jpg")
    assert mem_started.wait(timeout=2.0)

    dead_mem = mem
    mem.deleteLater()
    _flush_qt(8)
    assert shiboken6.isValid(dead_mem) is False

    mem_gate.set()
    assert qthreads.wait_orphans(3000)
    _flush_qt(6)

    mem_released: list[FnWorker] = []
    orig_mem_rel = db_detail_sections_mod.release
    monkeypatch.setattr(db_detail_sections_mod, "release", lambda wk: (mem_released.append(wk), orig_mem_rel(wk))[1])
    wk_mem = _make_finished_worker()
    MemImages._on_worker_done(dead_mem, None, "err", "https://img.example.invalid/still1.jpg", wk_mem)
    assert mem_released == [wk_mem]

    # Site 6: VhubSourceDrawer.probe_one / _on_probe_done (vhub_widgets.py)
    probe_started = threading.Event()
    probe_gate = threading.Event()

    def _gated_source_probe(_key: str) -> tuple[bool, int, str]:
        probe_started.set()
        probe_gate.wait(timeout=2.0)
        return (True, 42, "OK")

    src_entry = SimpleNamespace(
        key="demo_src",
        title="测试源",
        entry_url="https://vod.example.invalid/api.php/provide/vod/",
        enabled=True,
        archived=False,
        builtin=True,
        kind="maccms_json",
        requires_webengine=False,
    )
    drawer = VhubSourceDrawer(
        list_sources_fn=lambda: [src_entry],
        set_enabled_fn=lambda *_a: None,
        add_custom_fn=lambda *_a, **_kw: None,
        remove_custom_fn=lambda *_a: None,
        probe_fn=_gated_source_probe,
        webengine_ok=False,
    )
    drawer.probe_one("demo_src")
    assert probe_started.wait(timeout=2.0)

    dead_drawer = drawer
    drawer.deleteLater()
    _flush_qt(8)
    assert shiboken6.isValid(dead_drawer) is False

    probe_gate.set()
    assert qthreads.wait_orphans(3000)
    _flush_qt(6)

    drawer_released: list[FnWorker] = []
    orig_drawer_rel = vhub_widgets_mod.release
    monkeypatch.setattr(vhub_widgets_mod, "release", lambda wk: (drawer_released.append(wk), orig_drawer_rel(wk))[1])
    wk_drawer = _make_finished_worker()
    VhubSourceDrawer._on_probe_done(dead_drawer, (True, 42, "OK"), None, "demo_src", wk_drawer, dead_drawer._probe_gen)
    assert drawer_released == [wk_drawer]
    _flush_qt()

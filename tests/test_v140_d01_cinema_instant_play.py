"""COZONE Studio v1.4.0 D01 offline verification suite for CinemaHubPage instant play & route UX.

Covers:
1. Removal of blocking ``preflight=True`` 3-hop ``verify_stream_url`` check in ``_populate_routes``,
   optimistic lowest-EWMA-latency route startup, and player auto-failover recovery.
2. Unbound Douban/curated card immediate pause/clear + ``show_loading_stage`` (native & graceful fallback),
   ``match_playable_routes(..., fast_mode=True, timeout=2.2)`` signature-inspected fast hit + async backup backfill.
3. ``_cancel_playback_workers()`` at the start of ``_start_episode`` preventing rapid-click thread leaks.
4. True one-click route switch on both ``cross_match_btn`` (「换源」) and playback header pill ``route_pill_btn``
   preserving position, playback rate, paused state, and external subtitle track + offset while backfilling silently.
5. In-memory O(1) ``_rating_mem_cache``, 80ms ``ep_filter_edit`` debounce, ``os.scandir`` cache for local
   cache & sidecar subtitles, and ``deleteLater()`` on every ``QMenu`` / ``QDialog``.
6. Dual-theme WCAG >= 4.5:1 contrast and 1260x830 offscreen screenshots in ``obsidian`` & ``alabaster``.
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

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication, QMenu

from cozone.core.cinema_models import CinemaItem, CinemaSource, PlayEpisode, PlayRoute
from cozone.core.cinema_subtitles import SubtitleCue, SubtitleTrack
from cozone.core.settings import Settings
from cozone.gui.studio import cinema_poster_wall, cinema_sources_dialog, page_cinema
from cozone.gui.studio.cinema_poster_wall import (
    _alpha_composite,
    _wcag_contrast_ratio,
    aggregate_cinema_search_results,
    resolve_poster_wall_palette,
)
from cozone.gui.studio.page_cinema import CinemaHubPage
from cozone.gui.studio.theme import TOKENS, studio_theme

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 5) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _wait_until(app: QApplication, predicate, *, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


@pytest.fixture(autouse=True)
def _isolated_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cozone.core import settings as settings_mod
    from cozone.gui.studio.media_focus import reset_media_focus_for_tests

    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for d in (app_root, appdata, localappdata, home, temp):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    for mod in (page_cinema, cinema_sources_dialog):
        if hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)
    for mod_name in ("cozone.gui.studio.cinema_player", "cozone.gui.studio.cinema_player_window"):
        loaded_mod = sys.modules.get(mod_name)
        if loaded_mod is not None and hasattr(loaded_mod, "app_dir"):
            monkeypatch.setattr(loaded_mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


class _FakeMp(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 2_400_000
        self.rate = 1.0
        self.sources: list[str] = []
        self.cleared_sources = 0
        self.stop_calls = 0
        self.pause_calls = 0
        self.play_calls = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState

    def playbackState(self):  # noqa: N802
        return self._state

    def playbackRate(self) -> float:  # noqa: N802
        return self.rate

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self.rate = float(rate)

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))
        self.positionChanged.emit(self.pos)

    def duration(self) -> int:
        return self.dur

    def play(self) -> None:
        self.play_calls += 1
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self.pause_calls += 1
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.stop_calls += 1
        self.pos = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.playbackStateChanged.emit(self._state)

    def setSource(self, qurl) -> None:  # noqa: N802
        u = qurl.toString()
        if not u:
            self.cleared_sources += 1
        else:
            self.sources.append(u)

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _make_route(
    sid: str,
    name: str,
    *,
    ep_count: int = 4,
    latency_ms: int = 200,
    quality: str = "1080P",
) -> PlayRoute:
    eps = tuple(
        PlayEpisode(
            f"第{i:02d}集" if ep_count > 1 else "正片",
            f"https://{sid}.example.invalid/{name}/ep{i}.m3u8",
            i - 1,
        )
        for i in range(1, ep_count + 1)
    )
    return PlayRoute(
        name=f"{name} · m3u8",
        source_id=sid,
        source_name=name,
        episodes=eps,
        quality=quality,
        latency_ms=latency_ms,
    )


def _make_item(
    key: str,
    title: str,
    routes: tuple[PlayRoute, ...] = (),
    *,
    source_id: str = "curated_movie_hot",
    source_name: str = "豆瓣精选",
    year: str = "2024",
    category: str = "科幻片",
    remarks: str = "豆瓣8.8",
    poster_url: str = "",
) -> CinemaItem:
    return CinemaItem(
        key=key,
        title=title,
        source_id=source_id,
        source_name=source_name,
        year=year,
        category=category,
        remarks=remarks,
        poster_url=poster_url,
        routes=routes,
    )


def _attach_fake_player(page: CinemaHubPage, monkeypatch: pytest.MonkeyPatch) -> _FakeMp:
    monkeypatch.setattr(page, "_request_poster", lambda _u: None)
    page.grid_delegate._request_poster = lambda _u: None
    page.hero_banner._request_poster = lambda _u: None
    mp = _FakeMp(parent=page.player)
    page.player._mp = mp
    monkeypatch.setattr(
        page.player._proxy,
        "register_stream",
        lambda url, **_kw: f"http://127.0.0.1:49990/proxy?u={url}",
    )
    monkeypatch.setattr(page.player, "_refresh_media_info", lambda: None)
    monkeypatch.setattr(page, "_enrich_watch_meta_async", lambda _it: None)
    return mp


def _seed_poster(page: CinemaHubPage, url: str, c1: str, c2: str, tag: str) -> None:
    img = QImage(336, 464, QImage.Format_ARGB32)
    grad = QLinearGradient(0, 0, 336, 464)
    grad.setColorAt(0.0, QColor(c1))
    grad.setColorAt(1.0, QColor(c2))
    p = QPainter(img)
    p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing, True)
    p.fillRect(img.rect(), grad)
    p.setPen(QColor(255, 255, 255, 48))
    p.drawEllipse(36, 48, 260, 260)
    p.setFont(QFont("Segoe UI", 18, QFont.Bold))
    p.setPen(QColor(248, 250, 252))
    p.drawText(img.rect().adjusted(20, 40, -20, -40), Qt.AlignCenter | Qt.TextWordWrap, tag)
    p.end()
    page._poster_cache.put_image(url, cinema_poster_wall._scale_crop_qimage(img, 168, 232), dpr=1.0)


# ==============================================================================
# 1. Static AST & Hygiene Verification
# ==============================================================================


def test_d01_static_hygiene_no_preflight_hex_bare_except_and_delete_later() -> None:
    fp = _REPO_ROOT / "cozone" / "gui" / "studio" / "page_cinema.py"
    raw = fp.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM forbidden"
    assert b"\r\n" not in raw, "CRLF forbidden"
    src = raw.decode("utf-8")
    assert _HEX_LITERAL_RE.findall(src) == [], "Hardcoded #hex color found in page_cinema.py"

    tree = ast.parse(src)
    methods: dict[str, ast.FunctionDef] = {}
    silent_excepts: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            methods[node.name] = node
        elif isinstance(node, ast.ExceptHandler):
            tname = ast.unparse(node.type) if node.type else "bare"
            is_pass = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
            if tname == "bare" or (tname == "Exception" and is_pass):
                silent_excepts.append(node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setToolTip"
            and node.args
        ):
            arg = node.args[-1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                assert len(re.sub(r"\s+", "", arg.value)) <= 20, f"L{node.lineno} tooltip > 20 chars: {arg.value!r}"
    assert silent_excepts == [], f"Bare/silent except found at {silent_excepts}"

    # _populate_routes must NOT call _start_episode with preflight=True or verify_stream_url
    pop_fn = methods["_populate_routes"]
    pop_src = ast.unparse(pop_fn)
    assert "preflight=True" not in pop_src
    assert "verify_stream_url" not in pop_src

    # _start_episode must call _cancel_playback_workers() and must NOT block on verify_stream_url
    start_fn = methods["_start_episode"]
    start_src = ast.unparse(start_fn)
    assert "self._cancel_playback_workers()" in start_src
    assert "verify_stream_url" not in start_src
    assert start_src.index("self._cancel_playback_workers()") < start_src.index("self.player.play_episode")

    # Every QMenu / QDialog created in page_cinema.py must have a deleteLater() cleanup in the same method
    menu_dialog_funcs: list[str] = []
    for fn_name, fn_node in methods.items():
        fn_src = ast.unparse(fn_node)
        if "QMenu(" in fn_src or "QDialog(" in fn_src:
            menu_dialog_funcs.append(fn_name)
            assert "deleteLater()" in fn_src, f"{fn_name} creates QMenu/QDialog without deleteLater()"
    assert len(menu_dialog_funcs) >= 5, f"Expected >=5 menu methods incl. route pill menu, got {menu_dialog_funcs}"
    assert "route_pill_btn" in CinemaHubPage._LAZY_WATCH_ATTRS


# ==============================================================================
# 2. Optimistic Instant Play (No Preflight) + Lowest-EWMA Selection + Failover
# ==============================================================================


def test_d01_optimistic_instant_play_skips_preflight_picks_lowest_ewma_and_failovers(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    mp = _attach_fake_player(page, monkeypatch)
    monkeypatch.setattr(page, "_cross_match_current", lambda **_kw: None)

    preflight_calls: list[str] = []
    monkeypatch.setattr(page_cinema, "verify_stream_url", lambda url, **_kw: preflight_calls.append(url) or True)

    # Live EWMA map puts vod_fast (index 2) as lowest latency (95ms) over vod_slow (880ms) and vod_mid (310ms)
    ewma_table = {"vod_slow": 880, "vod_mid": 310, "vod_fast": 95}
    monkeypatch.setattr(page_cinema, "get_source_latency_ms", lambda sid: ewma_table.get(sid, 0))

    try:
        rt_slow = _make_route("vod_slow", "慢速源", ep_count=4, latency_ms=200)
        rt_mid = _make_route("vod_mid", "中速源", ep_count=4, latency_ms=310)
        rt_fast = _make_route("vod_fast", "低延迟源", ep_count=4, latency_ms=400)
        item = _make_item("ewma_test|2024", "低延迟直启测试", routes=(rt_slow, rt_mid, rt_fast))

        page.open_item(item, auto_play=True)
        _flush_qt(qapp)

        # Zero blocking preflight calls; playback started immediately on lowest-EWMA route (index 2)!
        assert preflight_calls == []
        assert page._cur_route_idx == 2
        assert page.route_combo.currentIndex() == 2
        assert page.route_pill_btn.text() == "换源 3/3"
        assert len(mp.sources) == 1
        assert "vod_fast" in mp.sources[0]
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState

        # Simulate playback error -> player auto-failover moves to next healthy route preserving position
        mp.pos = 64_000
        page.player._last_valid_pos_ms = 64_000
        page.player.playback_failed.emit("http 503")
        _flush_qt(qapp)

        assert preflight_calls == []
        assert page._cur_route_idx != 2
        assert len(mp.sources) == 2
        assert page.player._pending_seek_ms == 64_000
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 3. Unbound Douban Card: Immediate Clear + Loading Stage + Fast Mode + Backfill
# ==============================================================================


def test_d01_unbound_douban_card_loading_stage_fast_mode_and_bg_backfill(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    mp = _attach_fake_player(page, monkeypatch)

    try:
        # Step 1: Start playing Movie A (3 routes so initial open does not trigger unmocked cross-match)
        rt_a1 = _make_route("vod_a1", "片源A1", ep_count=1, latency_ms=140)
        rt_a2 = _make_route("vod_a2", "片源A2", ep_count=1, latency_ms=220)
        rt_a3 = _make_route("vod_a3", "片源A3", ep_count=1, latency_ms=310)
        movie_a = _make_item(
            "movie_a|2024",
            "旧片A",
            routes=(rt_a1, rt_a2, rt_a3),
            source_id="vod_a1",
            source_name="片源A1",
        )
        page.open_item(movie_a, auto_play=True)
        _flush_qt(qapp)
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        assert len(mp.sources) == 1

        # Step 2: Attach Wave-2 show_loading_stage spy on player & gate match_playable_routes
        loading_calls: list[tuple[str, str]] = []
        monkeypatch.setattr(
            page.player,
            "show_loading_stage",
            lambda title, detail="": loading_calls.append((title, detail)),
            raising=False,
        )

        fast_entered = threading.Event()
        fast_release = threading.Event()
        match_calls: list[dict[str, object]] = []
        rt_b_fast = _make_route("vod_b1", "快线B1", ep_count=1, latency_ms=110)
        rt_b_bak1 = _make_route("vod_b2", "备线B2", ep_count=1, latency_ms=210)
        rt_b_bak2 = _make_route("vod_b3", "备线B3", ep_count=1, latency_ms=320)

        def _fake_match(sources, title, *, year="", proxy=None, timeout=4.0, fast_mode=False, stop=None):
            match_calls.append({"title": title, "year": year, "timeout": timeout, "fast_mode": fast_mode})
            if fast_mode:
                fast_entered.set()
                fast_release.wait(timeout=3.0)
                return (rt_b_fast,)
            return (rt_b_fast, rt_b_bak1, rt_b_bak2)

        monkeypatch.setattr(page_cinema, "match_playable_routes", _fake_match)

        # Open unbound Douban card Movie B (routes=())
        movie_b = _make_item("douban_b|2025", "豆瓣新片B", routes=(), source_id="curated_movie_hot")
        cleared_before = mp.cleared_sources
        stops_before = mp.stop_calls
        page.open_item(movie_b, auto_play=True)
        assert fast_entered.wait(timeout=3.0)

        # BEFORE fast_mode finishes: old video/audio is ALREADY stopped & cleared and loading stage is shown!
        assert mp.playbackState() == QMediaPlayer.PlaybackState.StoppedState
        assert mp.stop_calls > stops_before
        assert mp.cleared_sources > cleared_before
        assert len(loading_calls) == 1 and loading_calls[0][0] == "豆瓣新片B"
        assert page.route_combo.count() == 0
        assert match_calls[0]["fast_mode"] is True
        assert abs(float(match_calls[0]["timeout"]) - 2.2) < 1e-6

        # Release fast route -> plays immediately, then async background backfill merges remaining routes!
        fast_release.set()
        assert _wait_until(
            qapp,
            lambda: (
                page._cur_item is not None
                and page._cur_item.key == movie_b.key
                and len(page._cur_item.routes) == 3
                and len(mp.sources) == 2
            ),
            timeout_s=4.0,
        )
        assert "vod_b1" in mp.sources[-1]
        assert page.route_combo.count() == 3
        assert page.route_pill_btn.text() == "换源 1/3"
        assert any(c["fast_mode"] is False for c in match_calls), f"Expected background backfill call: {match_calls}"
        # Playback was NOT restarted when backup routes merged in background (still only 1 play for Movie B)
        assert len(mp.sources) == 2

        # Step 3: Graceful fallback when player.show_loading_stage does NOT exist (Wave-1 standalone)
        monkeypatch.delattr(page.player, "show_loading_stage", raising=False)
        assert getattr(page.player, "show_loading_stage", None) is None

        # Also test inspect.signature compatibility with a legacy callable lacking fast_mode!
        legacy_calls: list[tuple[str, float]] = []

        def _legacy_match(sources, title, year="", proxy=None, timeout=8.0, stop=None):
            legacy_calls.append((title, timeout))
            return (rt_b_fast,)

        monkeypatch.setattr(page_cinema, "match_playable_routes", _legacy_match)
        movie_c = _make_item("douban_c|2025", "兼容降级影片C", routes=(), source_id="curated_movie_hot")
        page.open_item(movie_c, auto_play=True)
        assert page.player._stage_stack.currentWidget() is page.player._placeholder
        assert "兼容降级影片C" in page.player._placeholder.text()
        assert page.player.state_badge.text() == "匹配线路中…"
        assert _wait_until(
            qapp,
            lambda: page._cur_item is not None and page._cur_item.key == movie_c.key and page._cur_item.playable,
            timeout_s=4.0,
        )
        assert legacy_calls and legacy_calls[0][0] == "兼容降级影片C"
        assert abs(legacy_calls[0][1] - 2.2) < 1e-6
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 4. _cancel_playback_workers() at Start of _start_episode
# ==============================================================================


def test_d01_start_episode_cancels_inflight_playback_workers_on_rapid_clicks(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    mp = _attach_fake_player(page, monkeypatch)
    monkeypatch.setattr(page, "_cross_match_current", lambda **_kw: None)

    from cozone.gui.qthreads import FnWorker

    gate = threading.Event()
    try:
        rt = _make_route("vod_rapid", "连点线路", ep_count=8, latency_ms=120)
        item = _make_item("rapid|2024", "快速连点剧", routes=(rt,))
        page.open_item(item, auto_play=False)
        _flush_qt(qapp)

        cancel_calls: list[int] = []
        orig_cancel = page._cancel_playback_workers

        def _spy_cancel():
            cancel_calls.append(len(page._playback_workers) + (1 if page._auto_sub_worker is not None else 0))
            return orig_cancel()

        monkeypatch.setattr(page, "_cancel_playback_workers", _spy_cancel)

        spawned: list[FnWorker] = []
        for ep_i in range(6):
            wk = FnWorker(lambda stop: gate.wait(timeout=2.0) and not stop(), abandon=True)
            sub_wk = FnWorker(lambda stop: gate.wait(timeout=2.0) and not stop(), abandon=True)
            wk.start()
            sub_wk.start()
            page._playback_workers.append(wk)
            page._active_workers.append(wk)
            page._auto_sub_worker = sub_wk
            page._active_workers.append(sub_wk)
            spawned.extend((wk, sub_wk))
            page._start_episode(0, ep_i, resume_ms=0)

        gate.set()
        assert len(cancel_calls) == 6
        assert all(c == 2 for c in cancel_calls)
        assert all(bool(w._cancel) for w in spawned)
        assert page._playback_workers == []
        assert page._auto_sub_worker is None
        assert page._cur_ep_idx == 5
        assert "ep6.m3u8" in mp.sources[-1]
    finally:
        gate.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 5. True One-Click Route Switch (cross_match_btn + route_pill_btn)
# ==============================================================================


def test_d01_one_click_route_switch_preserves_pos_rate_paused_subtitle_and_searches_bg(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    mp = _attach_fake_player(page, monkeypatch)

    bg_match_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        page,
        "_cross_match_current",
        lambda **kw: bg_match_calls.append(dict(kw)),
    )

    try:
        rt0 = _make_route("vod_r0", "线路0", ep_count=4, latency_ms=100)
        rt1 = _make_route("vod_r1", "线路1", ep_count=4, latency_ms=140)
        rt2 = _make_route("vod_r2", "线路2", ep_count=4, latency_ms=260)
        item = _make_item("switch|2024", "换源保态测试", routes=(rt0, rt1, rt2), source_id="vod_r0")

        page.open_item(item, auto_play=True)
        _flush_qt(qapp)

        # Sidebar stays hidden in widescreen mode; route_pill_btn is directly visible in _watch_hdr!
        assert page._watch_side.isHidden() is True
        assert page.route_pill_btn.parentWidget() is page._watch_hdr
        assert page.route_pill_btn.isVisible() is True
        assert page.route_pill_btn.text() == "换源 1/3"
        assert page._cur_route_idx == 0

        # Prepare rich playback state: position 185s, 1.5x speed, mounted external subtitle (+0.5s), paused!
        mp.pos = 185_000
        page.player._last_valid_pos_ms = 185_000
        page.player._dur_ms = 2_400_000
        idx_15 = page.player._RATES.index(1.5)
        page.player._rate_idx = idx_15
        page.player.rate_btn.setText("1.5x")
        mp.setPlaybackRate(1.5)

        track = SubtitleTrack(
            [SubtitleCue(180_000, 190_000, "测试外挂字幕台词")],
            source_name="chs.srt",
        )
        page.player.set_external_subtitles([("zh", "简体中文", "https://sub.example.invalid/chs.srt")])
        page.player.set_subtitle_track(track, "简体中文")
        page.nudge_subtitle_offset(500)
        assert page.sub_offset_lbl.text() == "+0.5s"

        # Mark route 1 as failed so one-click switch skips unhealthy route 1 and jumps straight to healthy route 2!
        page._failed_route_indices.add(1)
        page.player.pause_if_playing()
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PausedState

        bg_match_calls.clear()
        page.route_pill_btn.click()
        _flush_qt(qapp)

        assert page._cur_route_idx == 2, "Should skip failed route 1 and immediately switch to healthy route 2"
        assert page.route_pill_btn.text() == "换源 3/3"
        assert "vod_r2" in mp.sources[-1]
        assert page.player._pending_seek_ms == 185_000
        assert abs(mp.playbackRate() - 1.5) < 1e-6
        assert page.player.rate_btn.text() == "1.5x"
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PausedState
        assert page.player._user_paused_or_stopped is True
        assert page.player.state_badge.text() == "已暂停"
        assert page.player._sub_track is track
        assert page.player._sub_offset_ms == 500
        assert page.sub_offset_lbl.text() == "+0.5s"
        ext_subs = page.player.external_subtitles
        assert len(ext_subs() if callable(ext_subs) else ext_subs) == 1
        assert any(c.get("silent") is True for c in bg_match_calls)

        # Resume playback, clear failed route 1, and click 「换源」 button (cross_match_btn)
        page.player.toggle_play()
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        page._failed_route_indices.clear()
        bg_match_calls.clear()

        page.cross_match_btn.click()
        _flush_qt(qapp)

        assert page._cur_route_idx == 1
        assert page.route_pill_btn.text() == "换源 2/3"
        assert "vod_r1" in mp.sources[-1]
        assert mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        assert page.player._pending_seek_ms == 185_000
        assert abs(mp.playbackRate() - 1.5) < 1e-6
        assert page.player._sub_track is track
        assert page.player._sub_offset_ms == 500
        assert any(c.get("silent") is True for c in bg_match_calls)

        # Right-click route_pill_btn menu creates QMenu with all routes and cleans up via deleteLater()
        menu_actions: list[str] = []
        deleted_menus: list[QMenu] = []

        class _SpyMenu(QMenu):
            def exec(self, *_a, **_kw):  # noqa: A003
                menu_actions.extend(a.text() for a in self.actions() if a.text())
                return None

            def deleteLater(self):  # noqa: N802
                deleted_menus.append(self)
                return super().deleteLater()

        monkeypatch.setattr(page_cinema, "QMenu", _SpyMenu)
        page._open_route_pill_menu(QPoint(4, 4))
        assert len(menu_actions) == 4  # 3 routes + "搜索更多备用线路"
        assert len(deleted_menus) == 1

        # Single-route fallback: clicking cross_match_btn when only 1 route exists searches & switches with preserve_state=True
        rt_only = _make_route("vod_solo", "独苗线", ep_count=2, latency_ms=150)
        solo_item = _make_item("solo|2024", "单线电影", routes=(rt_only,), source_id="vod_solo")
        page.open_item(solo_item, auto_play=True)
        _flush_qt(qapp)
        assert page.route_pill_btn.text() == "换源 (1)"
        bg_match_calls.clear()
        page.cross_match_btn.click()
        _flush_qt(qapp)
        assert len(bg_match_calls) == 1
        assert bg_match_calls[0].get("auto_play_new") is True
        assert bg_match_calls[0].get("preserve_state") is True
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 6. Rating Memory Cache, 80ms ep_filter_edit Debounce & os.scandir Cache
# ==============================================================================


def test_d01_rating_mem_cache_ep_filter_debounce_and_scandir_cache(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    _attach_fake_player(page, monkeypatch)
    monkeypatch.setattr(page, "_cross_match_current", lambda **_kw: None)

    try:
        # 1) _rating_mem_cache: O(1) hit avoids repeated SQLite/regex lookups across paint frames
        lookup_calls: list[str] = []
        orig_resolve = page_cinema.resolve_rating_badge

        def _spy_resolve(title, *, remarks="", store=None):
            lookup_calls.append(title)
            return orig_resolve(title, remarks=remarks, store=store)

        monkeypatch.setattr(page_cinema, "resolve_rating_badge", _spy_resolve)
        rated_it = _make_item("r1|2024", "高分测试片", remarks="豆瓣9.2 · 4K")
        unrated_it = _make_item("r2|2024", "无评分冷门片XYZ", remarks="1080P")
        for _ in range(40):
            assert page._lookup_item_rating(rated_it) == "9.2"
            assert page._lookup_item_rating(unrated_it) == ""
        assert len(lookup_calls) == 2
        assert page._rating_mem_cache[(rated_it.title, rated_it.remarks)] == "9.2"
        assert page._rating_mem_cache[(unrated_it.title, unrated_it.remarks)] == ""

        # 2) ep_filter_edit: 80ms debounce coalesces rapid keystrokes into a single render
        rt45 = _make_route("vod_long", "长剧线", ep_count=45, latency_ms=150)
        long_item = _make_item("long45|2024", "长剧防抖测试", routes=(rt45,))
        page.open_item(long_item, auto_play=False)
        _flush_qt(qapp)
        assert page._ep_filter_timer.interval() == 80
        assert page.ep_filter_edit.isHidden() is False

        render_calls: list[str] = []
        orig_render = page._render_episode_buttons

        def _spy_render(route, *, active_idx):
            render_calls.append(page._ep_filter_text)
            return orig_render(route, active_idx=active_idx)

        monkeypatch.setattr(page, "_render_episode_buttons", _spy_render)
        for txt in ("第", "第2", "第25", "第25集"):
            page.ep_filter_edit.setText(txt)
        assert render_calls == [], "Debounce must prevent synchronous re-render on each keystroke"
        assert page._ep_filter_timer.isActive() is True

        assert _wait_until(qapp, lambda: len(render_calls) == 1, timeout_s=1.0)
        assert render_calls == ["第25集"]
        assert page._ep_flow.count() == 1
        assert "第25集" in page._ep_flow.itemAt(0).widget().text()

        # 3) os.scandir cache for local media cache & local sidecar subtitles
        ep0 = rt45.episodes[0]
        cache_fp = page._local_cache_path(long_item, ep0)
        cache_fp.parent.mkdir(parents=True, exist_ok=True)
        cache_fp.write_bytes(b"\x00" * (300 * 1024))
        srt_fp = cache_fp.with_suffix(".zh.srt")
        srt_fp.write_text("1\n00:00:01,000 --> 00:00:03,000\n你好\n", encoding="utf-8")

        page._invalidate_scandir_cache()
        scandir_calls: list[str] = []
        orig_scandir = os.scandir

        def _spy_scandir(path="."):
            scandir_calls.append(str(path))
            return orig_scandir(path)

        monkeypatch.setattr(os, "scandir", _spy_scandir)
        for _ in range(25):
            assert page._has_local_cache(long_item, ep0) == cache_fp
        for _ in range(10):
            subs = page._scan_local_subtitles_cached(cache_fp, title_hint=long_item.title)
            assert subs == [srt_fp]
        # Directory scanned only ONCE despite 35 combined local cache + subtitle lookups!
        assert len(scandir_calls) == 1

        # Deleting episode cache invalidates scandir cache immediately
        assert page.delete_episode_cache(long_item, ep0, silent=True) is True
        assert page._has_local_cache(long_item, ep0) is None
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 7. Dual-Theme WCAG >= 4.5:1 Contrast & 1260x830 Offscreen Screenshots
# ==============================================================================


def test_d01_dual_theme_contrast_and_1260x830_screenshots(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    _attach_fake_player(page, monkeypatch)
    monkeypatch.setattr(page, "_cross_match_current", lambda **_kw: None)

    screen_dir = Path(os.environ.get("COZONE_D01_SCREEN_DIR") or (tmp_path / "screens"))
    screen_dir.mkdir(parents=True, exist_ok=True)

    try:
        items = [
            aggregate_cinema_search_results(
                [
                    _make_item(
                        f"dune_{i}",
                        "沙丘2",
                        routes=(_make_route(f"vod_d{i}", f"极清{i}", ep_count=1, latency_ms=110 + i * 35),),
                        source_id=f"vod_d{i}",
                        poster_url="https://img.example.invalid/d01_dune2.png",
                        remarks="豆瓣8.3 · 4K",
                    )
                    for i in range(1, 6)
                ]
            )[0],
            _make_item(
                "blossoms|2024",
                "繁花",
                routes=(
                    _make_route("vod_b1", "蓝光一", ep_count=30, latency_ms=125),
                    _make_route("vod_b2", "蓝光二", ep_count=30, latency_ms=190),
                    _make_route("vod_b3", "蓝光三", ep_count=30, latency_ms=245),
                ),
                poster_url="https://img.example.invalid/d01_blossoms.png",
                category="国产剧",
                remarks="豆瓣8.7 · 全30集",
            ),
            _make_item(
                "3body|2023",
                "三体",
                routes=(
                    _make_route("vod_t1", "高清一", ep_count=30, latency_ms=140),
                    _make_route("vod_t2", "高清二", ep_count=30, latency_ms=215),
                ),
                poster_url="https://img.example.invalid/d01_3body.png",
                year="2023",
                category="科幻剧",
                remarks="豆瓣8.7 · 全30集",
            ),
            _make_item(
                "interstellar|2014",
                "星际穿越",
                routes=(_make_route("vod_i1", "原盘线", ep_count=1, latency_ms=98),),
                poster_url="https://img.example.invalid/d01_interstellar.png",
                year="2014",
                remarks="豆瓣9.4 · 4K",
            ),
        ]
        for it, (c1, c2) in zip(
            items,
            (("#1e3a8a", "#0f172a"), ("#7c2d12", "#1c1917"), ("#14532d", "#052e16"), ("#312e81", "#090d16")),
        ):
            _seed_poster(page, it.poster_url, c1, c2, it.title)

        page._store.record_progress(
            items[1],
            route_name=items[1].routes[0].name,
            episode_index=4,
            episode_name="第05集",
            episode_url=items[1].routes[0].episodes[4].url,
            position_ms=1_320_000,
            duration_ms=2_400_000,
        )
        page._refresh_continue_bar()
        page.apply_streaming_wave(items, final_wave=True)

        for th_name in ("obsidian", "alabaster"):
            studio_theme.apply(th_name, app=qapp)
            page._on_theme_changed()
            pal = resolve_poster_wall_palette(th_name)
            th_bg = QColor(TOKENS[th_name]["bg"])
            th_surface = QColor(TOKENS[th_name]["surface"])
            th_card = QColor(TOKENS[th_name]["card"])
            th_card2 = QColor(TOKENS[th_name]["card2"])
            assert _wcag_contrast_ratio(pal["title_fg"], th_bg) >= 4.5
            assert _wcag_contrast_ratio(pal["subtitle_fg"], th_bg) >= 4.5
            for backdrop in (QColor(0, 0, 0), QColor(255, 255, 255), th_bg, th_surface):
                assert _wcag_contrast_ratio(pal["badge_fg"], _alpha_composite(pal["badge_bg"], backdrop)) >= 4.5
                assert _wcag_contrast_ratio(pal["resume_fg"], _alpha_composite(pal["resume_bg"], backdrop)) >= 4.5
            assert _wcag_contrast_ratio(QColor(TOKENS[th_name]["text"]), th_card) >= 4.5
            assert _wcag_contrast_ratio(QColor(TOKENS[th_name]["text"]), th_card2) >= 4.5

            # 1) CinemaHubPage discover poster wall 1260x830
            page.set_section("cinema_discover")
            page.resize(1260, 830)
            page.show()
            _flush_qt(qapp)
            hub_png = screen_dir / f"D01_cinema_hub_{th_name}.png"
            assert page.grab().save(str(hub_png))
            hub_img = QImage(str(hub_png))
            assert (hub_img.width(), hub_img.height()) == (1260, 830)

            # 2) CinemaPlayerWindow widescreen header with one-click route_pill_btn 1260x830
            page.open_item(items[1], auto_play=True)
            page._player_win.resize(1260, 830)
            page._player_win.show()
            _flush_qt(qapp)
            assert page.route_pill_btn.isVisible() is True
            assert page.route_pill_btn.text() == "换源 1/3"
            player_png = screen_dir / f"D01_player_route_pill_{th_name}.png"
            assert page._player_win.grab().save(str(player_png))
            p_img = QImage(str(player_png))
            assert (p_img.width(), p_img.height()) == (1260, 830)
    finally:
        studio_theme.apply(prev_theme, app=qapp)
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)

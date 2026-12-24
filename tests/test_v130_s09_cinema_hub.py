"""COZONE Studio v1.3.0 S09 offline verification suite for CinemaHubPage & CinemaPosterWall.

Covers:
1. Elimination of all 35 bare ``except Exception: pass`` blocks in ``page_cinema.py`` (and ``cinema_poster_wall.py``),
   plus zero hardcoded ``#RRGGBB`` hex, ``setToolTip <= 20`` non-whitespace chars, and pure UTF-8 LF hygiene.
2. Normalized cross-source search aggregation (``aggregate_cinema_search_results``) across 52 MacCMS sources:
   collapsing duplicate hits sharing normalized ``(title, year/media_type)`` into one primary poster card
   with compact source-count & fastest-latency badge (e.g. ``5源 · 180ms``), attaching every alternate source
   line so opening the player exposes all lines immediately without duplicate wall clutter.
3. Live in-place ``<50ms`` flicker-free "继续观看" progress card refresh when the standalone player emits
   progress snapshots or closes, keeping >= 4.5:1 contrast in ``obsidian`` & ``alabaster`` and rendering
   1260x830 offscreen screenshots in both themes.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QProgressBar, QStyleOptionViewItem

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.settings import Settings
from cozone.gui.studio import cinema_poster_wall, cinema_sources_dialog, page_cinema
from cozone.gui.studio.cinema_poster_wall import (
    _CARD_H,
    _CARD_W,
    _CinemaGridModel,
    _CinemaPosterDelegate,
    _PosterCache,
    _alpha_composite,
    _wcag_contrast_ratio,
    aggregate_cinema_search_results,
    cinema_search_group_key,
    format_poster_route_badge,
    format_poster_source_latency_badge,
    normalize_cinema_media_type,
    normalize_cinema_search_title,
    resolve_poster_wall_palette,
)
from cozone.gui.studio.page_cinema import CinemaHubPage
from cozone.gui.studio.theme import STUDIO_THEMES, TOKENS, studio_theme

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
        self.sources: list[str] = []
        self._state = QMediaPlayer.PlaybackState.StoppedState

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))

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

    def setSource(self, qurl) -> None:  # noqa: N802
        self.sources.append(qurl.toString())

    def setPlaybackRate(self, _rate: float) -> None:  # noqa: N802
        return None

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _make_maccms_hit(
    src_idx: int,
    *,
    title: str,
    year: str = "2024",
    category: str = "科幻片",
    latency_ms: int = 240,
    quality: str = "1080P",
    ep_count: int = 1,
    poster_url: str = "",
    key: str | None = None,
    remarks: str = "",
) -> CinemaItem:
    sid = f"vod_mac_{src_idx:02d}"
    sname = f"片源{src_idx:02d}"
    eps = tuple(
        PlayEpisode(
            f"第{i:02d}集" if ep_count > 1 else "正片",
            f"https://cdn{src_idx:02d}.example.invalid/{sid}/{title}_{year}_{category}/ep{i}.m3u8",
            i - 1,
        )
        for i in range(1, ep_count + 1)
    )
    rt = PlayRoute(
        name=f"{sname} · m3u8",
        source_id=sid,
        source_name=sname,
        episodes=eps,
        quality=quality,
        latency_ms=latency_ms,
    )
    return CinemaItem(
        key=key if key is not None else f"{sid}_{title}_{year}_{category}_{src_idx}",
        title=title,
        source_id=sid,
        source_name=sname,
        vod_id=f"{src_idx:04d}",
        poster_url=poster_url,
        year=year,
        area="美国" if category in ("科幻片", "电影") else "中国大陆",
        category=category,
        remarks=remarks or (f"更新至第{ep_count}集" if ep_count > 1 else f"{quality}中字"),
        routes=(rt,),
    )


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
# 1. Static AST Guard: 0 Bare Silent Excepts, 0 Hex, Tooltips <= 20, UTF-8 LF
# ==============================================================================


def test_s09_zero_bare_silent_excepts_hex_tooltips_and_utf8_lf() -> None:
    targets = [
        _REPO_ROOT / "cozone" / "gui" / "studio" / "page_cinema.py",
        _REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_poster_wall.py",
    ]
    for fp in targets:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {fp.name}"
        src = raw.decode("utf-8")
        assert _HEX_LITERAL_RE.findall(src) == [], f"Hardcoded #hex color found in {fp.name}"
        assert "shiboken6" in src and "isValid" in src, f"Expected shiboken6.isValid guard in {fp.name}"

        tree = ast.parse(src)
        silent_excepts: list[int] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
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
                    non_ws = len(re.sub(r"\s+", "", arg.value))
                    assert non_ws <= 20, f"{fp.name}:L{node.lineno} tooltip > 20 chars: {arg.value!r}"
        assert silent_excepts == [], f"{fp.name} still has bare/silent except blocks at lines {silent_excepts}"

    assert page_cinema.aggregate_cinema_search_results is aggregate_cinema_search_results


# ==============================================================================
# 2. 52-Source Cross-Source Duplicate Search Aggregation & Player Line Exposure
# ==============================================================================


def test_s09_aggregate_cinema_search_results_52_maccms_sources_and_disambiguation() -> None:
    # 52 MacCMS sources returning the same 2024 movie with noisy/traditional/fullwidth titles & varied latencies
    noisy_titles = (
        "《沙丘2》(2024) 4K蓝光",
        "沙丘2 HD中字",
        "沙丘２",
        "沙丘2 [TC抢先版]",
        "沙丘2",
        "沙丘2 1080P未删减版",
    )
    hits_52: list[CinemaItem] = []
    for i in range(1, 53):
        lat = 180 if i == 17 else (210 + ((i * 37) % 850))
        yr = "" if i % 9 == 0 else "2024"
        cat = "" if i % 11 == 0 else ("科幻片" if i % 2 == 0 else "电影")
        poster = "https://img.example.invalid/dune2.jpg" if i == 5 else ""
        hits_52.append(
            _make_maccms_hit(
                i,
                title=noisy_titles[i % len(noisy_titles)],
                year=yr,
                category=cat,
                latency_ms=lat,
                quality="4K" if i in (5, 17) else "1080P",
                poster_url=poster,
            )
        )

    # Distinct works that MUST NOT collapse together:
    # - Same title, different release years (1984 vs 2021)
    dune_1984 = _make_maccms_hit(61, title="沙丘", year="1984", category="科幻片", latency_ms=320)
    dune_2021 = _make_maccms_hit(62, title="沙丘", year="2021", category="科幻片", latency_ms=250)
    # - Same title & year, different media types (TV vs Anime vs Movie)
    three_body_tv = _make_maccms_hit(63, title="三体", year="2023", category="国产剧", ep_count=30, latency_ms=220)
    three_body_tv_trad = _make_maccms_hit(64, title="三體 HD", year="2023", category="大陆剧", ep_count=30, latency_ms=165)
    three_body_anime = _make_maccms_hit(65, title="三体", year="2023", category="国产动漫", ep_count=15, latency_ms=290)
    three_body_movie = _make_maccms_hit(66, title="三体", year="2023", category="电影", ep_count=1, latency_ms=340)
    # - Season variants collapse within season 2, stay separate from season 1
    qyn_s1 = _make_maccms_hit(67, title="庆余年 第一季", year="2019", category="国产剧", ep_count=46, latency_ms=310)
    qyn_s2_a = _make_maccms_hit(68, title="庆余年 第二季", year="2024", category="国产剧", ep_count=36, latency_ms=260)
    qyn_s2_b = _make_maccms_hit(69, title="慶餘年 S02 4K", year="2024", category="电视剧", ep_count=36, latency_ms=190)

    combined = hits_52 + [
        dune_1984,
        dune_2021,
        three_body_tv,
        three_body_tv_trad,
        three_body_anime,
        three_body_movie,
        qyn_s1,
        qyn_s2_a,
        qyn_s2_b,
    ]
    aggregated = aggregate_cinema_search_results(combined)

    # 52 Dune2 -> 1, Dune 1984 -> 1, Dune 2021 -> 1, ThreeBody (TV/Anime/Movie) -> 3, QYN (S1/S2) -> 2 => 8 cards total!
    assert len(aggregated) == 8

    dune2_card = aggregated[0]
    assert dune2_card.title == "沙丘2"
    assert dune2_card.year == "2024"
    assert dune2_card.poster_url == "https://img.example.invalid/dune2.jpg"
    assert len(dune2_card.routes) == 52
    assert dune2_card.routes[0].latency_ms == 180
    assert dune2_card.routes[0].source_id == "vod_mac_17"
    assert format_poster_source_latency_badge(dune2_card) == "52源 · 180ms"
    assert format_poster_route_badge(dune2_card) == "52源 · 180ms"

    # Five-source subset badge format check (`5源 · 180ms`)
    five_src = aggregate_cinema_search_results(
        [
            _make_maccms_hit(1, title="沙丘2", latency_ms=420),
            _make_maccms_hit(2, title="沙丘2 HD中字", latency_ms=180),
            _make_maccms_hit(3, title="沙丘２", latency_ms=310),
            _make_maccms_hit(4, title="《沙丘2》(2024)", year="", latency_ms=520),
            _make_maccms_hit(5, title="沙丘2 4K蓝光", latency_ms=260),
        ]
    )
    assert len(five_src) == 1
    assert len(five_src[0].routes) == 5
    assert five_src[0].routes[0].latency_ms == 180
    assert format_poster_route_badge(five_src[0]) == "5源 · 180ms"

    # Traditional/Simplified TV pair merged; Anime & Movie stayed distinct
    by_group = {cinema_search_group_key(it): it for it in aggregated}
    assert ("沙丘", "1984", "movie") in by_group
    assert ("沙丘", "2021", "movie") in by_group
    tb_tv = by_group[("三体", "2023", "tv")]
    assert len(tb_tv.routes) == 2
    assert tb_tv.routes[0].latency_ms == 165
    assert format_poster_route_badge(tb_tv) == "2源 · 165ms"
    assert len(by_group[("三体", "2023", "anime")].routes) == 1
    assert len(by_group[("三体", "2023", "movie")].routes) == 1

    # Season normalization
    assert normalize_cinema_search_title("慶餘年 S02 4K") == "庆余年:s2"
    assert normalize_cinema_media_type(three_body_anime) == "anime"
    qyn2 = by_group[("庆余年:s2", "2024", "tv")]
    assert len(qyn2.routes) == 2 and qyn2.routes[0].latency_ms == 190
    assert len(by_group[("庆余年:s1", "2019", "tv")].routes) == 1


def test_s09_search_wall_paints_source_latency_badge_and_player_exposes_all_lines(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    monkeypatch.setattr(page, "_request_poster", lambda _u: None)
    page.grid_delegate._request_poster = lambda _u: None
    page.hero_banner._request_poster = lambda _u: None
    mp = _FakeMp(parent=page.player)
    page.player._mp = mp
    monkeypatch.setattr(page.player._proxy, "register_stream", lambda *_a, **_kw: "http://127.0.0.1:49991/s/index.m3u8")
    monkeypatch.setattr(page.player, "_refresh_media_info", lambda: None)
    monkeypatch.setattr(page_cinema, "verify_stream_url", lambda *_a, **_kw: True)
    monkeypatch.setattr(page, "_cross_match_current", lambda **_kw: None)

    try:
        page.resize(1260, 830)
        page.show()
        _flush_qt(qapp)

        # Simulate two streaming search waves arriving from 5 different MacCMS sources with distinct keys
        page._current_keyword = "沙丘2"
        reset_spy: list[int] = []
        page.grid_model.modelReset.connect(lambda: reset_spy.append(1))
        page._show_skeletons(6)
        reset_spy.clear()

        wave1 = [
            _make_maccms_hit(1, title="沙丘2", latency_ms=420, key="src1_dune2"),
            _make_maccms_hit(2, title="沙丘2 HD中字", latency_ms=290, key="src2_dune2"),
        ]
        wave2 = [
            _make_maccms_hit(3, title="沙丘２", latency_ms=180, key="src3_dune2", quality="4K"),
            _make_maccms_hit(4, title="《沙丘2》(2024)", year="", latency_ms=510, key="src4_dune2"),
            _make_maccms_hit(5, title="沙丘2 蓝光", latency_ms=340, key="src5_dune2"),
        ]
        page.apply_streaming_wave(wave1, final_wave=False, aggregate_search=True)
        page.apply_streaming_wave(wave2, final_wave=True, aggregate_search=True)
        _flush_qt(qapp)

        # Collapsed into 1 primary poster card with 0 model resets
        assert reset_spy == []
        assert page.grid_model.rowCount() == 1
        card = page.grid_model.item_at(0)
        assert card is not None
        assert len(card.routes) == 5
        assert card.routes[0].latency_ms == 180
        assert format_poster_route_badge(card) == "5源 · 180ms"

        # Verify delegate actually paints "5源 · 180ms" cleanly on the card
        drawn_texts: list[str] = []

        class _SpyPainter(QPainter):
            def drawText(self, *args, **kwargs):  # noqa: N802
                if args and isinstance(args[-1], str):
                    drawn_texts.append(args[-1])
                return super().drawText(*args, **kwargs)

        canvas = QImage(_CARD_W, _CARD_H, QImage.Format_ARGB32)
        canvas.fill(QColor(TOKENS["obsidian"]["bg"]))
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, _CARD_W, _CARD_H)
        sp = _SpyPainter(canvas)
        try:
            page.grid_delegate.paint(sp, opt, page.grid_model.index(0, 0))
        finally:
            sp.end()
        assert any("5源 · 180ms" == t for t in drawn_texts), f"Expected '5源 · 180ms' in {drawn_texts}"

        # Clicking the collapsed card opens player & immediately exposes all 5 source lines, fastest first!
        page._on_grid_clicked(page.grid_model.index(0, 0))
        assert _wait_until(qapp, lambda: page._player_win.isVisible() and page.route_combo.count() == 5)
        assert page.route_combo.count() == 5
        assert page.route_combo.currentIndex() == 0
        assert "180ms" in page.route_combo.itemText(0)

        # End-to-end _on_search_submitted() across 52 MacCMS sources -> 1 collapsed card -> 52 lines in player
        page._player_win.close()
        _flush_qt(qapp)
        hits_52 = [
            _make_maccms_hit(
                i,
                title="沙丘2" if i % 2 == 0 else "《沙丘2》(2024) 4K蓝光",
                year="" if i % 10 == 0 else "2024",
                category="科幻片",
                latency_ms=160 if i == 9 else (200 + i * 11),
                quality="4K" if i == 9 else "1080P",
                key=f"e2e_src_{i:02d}",
            )
            for i in range(1, 53)
        ]

        def _fake_search(srcs, kw, **kwargs):
            on_batch = kwargs.get("on_batch")
            if callable(on_batch):
                on_batch(hits_52[:12], 12, 52)
            return hits_52, {f"vod_mac_{i:02d}": "ok" for i in range(1, 53)}, 0

        monkeypatch.setattr(page_cinema, "search_cinema_sources", _fake_search)
        page.search_edit.setText("沙丘2")
        page._on_search_submitted()
        assert _wait_until(
            qapp,
            lambda: page._catalog_worker is None
            and page.grid_model.rowCount() == 1
            and page.grid_model.item_at(0) is not None
            and len(page.grid_model.item_at(0).routes) == 52,
        )
        card_52 = page.grid_model.item_at(0)
        assert card_52 is not None
        assert format_poster_route_badge(card_52) == "52源 · 160ms"
        page.open_item(card_52, auto_play=True)
        assert _wait_until(qapp, lambda: page.route_combo.count() == 52)
        assert page.route_combo.count() == 52
        assert "160ms" in page.route_combo.itemText(0)
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 3. Live In-Place <50ms Flicker-Free "继续观看" Refresh on Progress & Close
# ==============================================================================


def test_s09_continue_watching_live_in_place_refresh_under_50ms_on_progress_and_close(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    monkeypatch.setattr(page, "_request_poster", lambda _u: None)
    page.grid_delegate._request_poster = lambda _u: None
    page.hero_banner._request_poster = lambda _u: None
    mp = _FakeMp(parent=page.player)
    page.player._mp = mp
    monkeypatch.setattr(page.player._proxy, "register_stream", lambda *_a, **_kw: "http://127.0.0.1:49992/s/index.m3u8")
    monkeypatch.setattr(page.player, "_refresh_media_info", lambda: None)
    monkeypatch.setattr(page_cinema, "verify_stream_url", lambda *_a, **_kw: True)
    monkeypatch.setattr(page, "_cross_match_current", lambda **_kw: None)

    try:
        page.resize(1260, 830)
        page.show()
        _flush_qt(qapp)

        poster_a = "https://img.example.invalid/live_a.png"
        poster_b = "https://img.example.invalid/live_b.png"
        _seed_poster(page, poster_a, "#1e3a8a", "#0f172a", "繁花")
        _seed_poster(page, poster_b, "#14532d", "#052e16", "三体")

        item_a = _make_maccms_hit(
            1,
            title="繁花",
            year="2024",
            category="国产剧",
            ep_count=30,
            latency_ms=180,
            poster_url=poster_a,
            key="繁花|2024",
        )
        item_b = _make_maccms_hit(
            2,
            title="三体",
            year="2023",
            category="国产剧",
            ep_count=24,
            latency_ms=210,
            poster_url=poster_b,
            key="三体|2023",
        )

        # Seed initial history for item_b then item_a (so item_a is slot 0, item_b is slot 1)
        page._store.record_progress(
            item_b,
            route_name=item_b.routes[0].name,
            episode_index=1,
            episode_name="第02集",
            episode_url=item_b.routes[0].episodes[1].url,
            position_ms=720_000,
            duration_ms=2_400_000,
        )
        time.sleep(0.01)
        page._store.record_progress(
            item_a,
            route_name=item_a.routes[0].name,
            episode_index=2,
            episode_name="第03集",
            episode_url=item_a.routes[0].episodes[2].url,
            position_ms=840_000,
            duration_ms=2_400_000,  # 35%
        )
        page._refresh_continue_bar()
        _flush_qt(qapp)

        assert page._continue_bar.isVisible() is True
        assert len(page._continue_card_slots) == 2
        slot_a = page._continue_card_by_key[item_a.key]
        slot_b = page._continue_card_by_key[item_b.key]
        card_a_id = id(slot_a.card)
        lbl_a_id = id(slot_a.prog_lbl)
        pb_a_id = id(slot_a.progress_bar)
        thumb_a_id = id(slot_a.thumb_lbl)
        card_b_id = id(slot_b.card)
        assert slot_a.prog_lbl.text() == "第03集 · 已看 35%"
        assert slot_a.progress_bar.value() == 35
        assert slot_a.thumb_lbl.property("thumbState") == "poster"

        # 1) Standalone player emits live progress_snapshot -> in-place update < 50ms, ZERO widget recreation!
        item_a_no_poster = CinemaItem(
            key=item_a.key,
            title=item_a.title,
            source_id=item_a.source_id,
            source_name=item_a.source_name,
            poster_url="",
            year=item_a.year,
            category=item_a.category,
            routes=item_a.routes,
        )
        t0 = time.perf_counter()
        page.player.progress_snapshot.emit(
            item_a_no_poster,
            item_a.routes[0].name,
            2,
            "第03集",
            item_a.routes[0].episodes[2].url,
            1_536_000,  # 64%
            2_400_000,
        )
        elapsed_ms_1 = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms_1 < 50.0, f"In-place progress update took {elapsed_ms_1:.2f}ms (>= 50ms)"

        slot_a_after = page._continue_card_by_key[item_a.key]
        assert id(slot_a_after.card) == card_a_id
        assert id(slot_a_after.prog_lbl) == lbl_a_id
        assert id(slot_a_after.progress_bar) == pb_a_id
        assert id(slot_a_after.thumb_lbl) == thumb_a_id
        assert id(page._continue_card_by_key[item_b.key].card) == card_b_id
        assert slot_a_after.prog_lbl.text() == "第03集 · 已看 64%"
        assert slot_a_after.progress_bar.value() == 64
        # Preserved cached poster thumbnail even though snapshot item omitted poster_url
        assert slot_a_after.thumb_lbl.property("thumbState") == "poster"

        # 2) Live progress on slot 1 (item_b) promotes card_b to index 0 IN-PLACE without recreating either widget!
        t1 = time.perf_counter()
        page.player.progress_snapshot.emit(
            item_b,
            item_b.routes[0].name,
            3,
            "第04集",
            item_b.routes[0].episodes[3].url,
            1_920_000,  # 80%
            2_400_000,
        )
        elapsed_ms_2 = (time.perf_counter() - t1) * 1000.0
        assert elapsed_ms_2 < 50.0, f"In-place promote update took {elapsed_ms_2:.2f}ms (>= 50ms)"
        assert page._continue_card_slots[0].item_key == item_b.key
        assert id(page._continue_card_slots[0].card) == card_b_id
        assert id(page._continue_card_slots[1].card) == card_a_id
        assert page._continue_card_slots[0].prog_lbl.text() == "第04集 · 已看 80%"
        assert page._continue_card_slots[0].progress_bar.value() == 80

        # 3) Closing the standalone player flushes final position & updates card IN-PLACE < 50ms!
        page.open_item(item_a, auto_play=True)
        assert _wait_until(qapp, lambda: page._player_win.isVisible() and len(mp.sources) >= 1)
        page.player._cur_item = item_a
        page.player._cur_route = item_a.routes[0]
        page.player._cur_episode = item_a.routes[0].episodes[2]
        page.player._dur_ms = 2_400_000
        page.player._last_valid_pos_ms = 2_040_000  # 85%
        mp.pos = 2_040_000
        mp.dur = 2_400_000

        t2 = time.perf_counter()
        page._player_win.close()
        elapsed_ms_close = (time.perf_counter() - t2) * 1000.0
        assert elapsed_ms_close < 50.0, f"Player close continue-card refresh took {elapsed_ms_close:.2f}ms (>= 50ms)"

        slot_a_closed = page._continue_card_by_key[item_a.key]
        assert id(slot_a_closed.card) == card_a_id
        assert id(slot_a_closed.prog_lbl) == lbl_a_id
        assert id(slot_a_closed.progress_bar) == pb_a_id
        assert slot_a_closed.prog_lbl.text() == "第03集 · 已看 85%"
        assert slot_a_closed.progress_bar.value() == 85
        assert slot_a_closed.entry.position_ms == 2_040_000
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 4. Dual-Theme Contrast (>= 4.5:1) & Offscreen 1260x830 Screenshots
# ==============================================================================


def test_s09_contrast_obsidian_alabaster_and_1260x830_screenshots(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_theme = studio_theme.preference or studio_theme.name
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    monkeypatch.setattr(page, "_request_poster", lambda _u: None)
    page.grid_delegate._request_poster = lambda _u: None
    page.hero_banner._request_poster = lambda _u: None

    try:
        # Build realistic aggregated multi-source search cards + Continue Watching progress cards
        featured_series = aggregate_cinema_search_results(
            [
                _make_maccms_hit(
                    i,
                    title="繁花",
                    year="2024",
                    category="国产剧",
                    ep_count=30,
                    latency_ms=145 if i == 1 else (190 + i * 28),
                    quality="4K" if i == 1 else "1080P",
                    poster_url="https://img.example.invalid/c09_blossoms.png",
                    key="繁花|2024" if i == 1 else f"blossoms_alt_{i}",
                    remarks="豆瓣8.7 · 共30集",
                )
                for i in range(1, 7)
            ]
        )[0]
        dune_multi = aggregate_cinema_search_results(
            [
                _make_maccms_hit(
                    i,
                    title="沙丘2",
                    year="2024",
                    category="科幻片",
                    latency_ms=180 if i == 2 else (240 + i * 35),
                    quality="4K" if i == 2 else "1080P",
                    poster_url="https://img.example.invalid/c09_dune2.png",
                    remarks="豆瓣8.3 · 4K蓝光",
                )
                for i in range(1, 6)
            ]
        )[0]
        interstellar_multi = aggregate_cinema_search_results(
            [
                _make_maccms_hit(
                    i,
                    title="星际穿越",
                    year="2014",
                    category="科幻片",
                    latency_ms=120 if i == 1 else (175 + i * 22),
                    quality="4K",
                    poster_url="https://img.example.invalid/c09_interstellar.png",
                    remarks="豆瓣9.4 · 4K原盘",
                )
                for i in range(1, 13)
            ]
        )[0]
        three_body_multi = aggregate_cinema_search_results(
            [
                _make_maccms_hit(
                    i,
                    title="三体",
                    year="2023",
                    category="国产剧",
                    ep_count=30,
                    latency_ms=165 if i == 3 else (210 + i * 40),
                    quality="1080P",
                    poster_url="https://img.example.invalid/c09_3body.png",
                    key="三体|2023" if i == 1 else f"three_body_alt_{i}",
                    remarks="豆瓣8.7 · 全30集",
                )
                for i in range(1, 9)
            ]
        )[0]
        oppenheimer_multi = aggregate_cinema_search_results(
            [
                _make_maccms_hit(
                    i,
                    title="奥本海默",
                    year="2023",
                    category="剧情片",
                    latency_ms=195 + i * 25,
                    quality="4K",
                    poster_url="https://img.example.invalid/c09_opp.png",
                    remarks="豆瓣8.8 · 4K中字",
                )
                for i in range(1, 7)
            ]
        )[0]
        long_season_multi = aggregate_cinema_search_results(
            [
                _make_maccms_hit(
                    i,
                    title="漫长的季节",
                    year="2023",
                    category="悬疑剧",
                    ep_count=12,
                    latency_ms=155 + i * 30,
                    quality="1080P",
                    poster_url="https://img.example.invalid/c09_season.png",
                    remarks="豆瓣9.4 · 全12集",
                )
                for i in range(1, 10)
            ]
        )[0]

        cards = [
            dune_multi,
            interstellar_multi,
            featured_series,
            three_body_multi,
            oppenheimer_multi,
            long_season_multi,
        ]
        assert format_poster_route_badge(dune_multi) == "5源 · 180ms"
        assert format_poster_route_badge(interstellar_multi) == "12源 · 120ms"

        palette_pairs = [
            ("#312e81", "#090d16"),
            ("#1e3a8a", "#0f172a"),
            ("#7c2d12", "#1c1917"),
            ("#14532d", "#052e16"),
            ("#3f3f46", "#18181b"),
            ("#1e293b", "#0f172a"),
        ]
        for it, (c1, c2) in zip(cards, palette_pairs):
            _seed_poster(page, it.poster_url, c1, c2, it.title)

        page._store.record_progress(
            three_body_multi,
            route_name=three_body_multi.routes[0].name,
            episode_index=3,
            episode_name="第04集",
            episode_url=three_body_multi.routes[0].episodes[3].url,
            position_ms=2_352_000,
            duration_ms=2_400_000,  # 98% -> 看至第4集 · 可续下一集
        )
        time.sleep(0.01)
        page._store.record_progress(
            featured_series,
            route_name=featured_series.routes[0].name,
            episode_index=2,
            episode_name="第03集",
            episode_url=featured_series.routes[0].episodes[2].url,
            position_ms=1_536_000,
            duration_ms=2_400_000,  # 64%
        )
        page._refresh_continue_bar()
        page.apply_streaming_wave(cards, final_wave=True)

        screen_dir = Path(os.environ.get("COZONE_C09_SCREEN_DIR") or (tmp_path / "screens"))
        screen_dir.mkdir(parents=True, exist_ok=True)

        for th_name in STUDIO_THEMES:
            studio_theme.apply(th_name, app=qapp)
            page.resize(1260, 830)
            page.show()
            page.grid_view.viewport().update()
            page.hero_banner.update()
            _flush_qt(qapp)

            # WCAG >= 4.5:1 audit for poster wall & continue cards
            pal = resolve_poster_wall_palette(th_name)
            th_bg = QColor(TOKENS[th_name]["bg"])
            th_surface = QColor(TOKENS[th_name]["surface"])
            th_card = QColor(TOKENS[th_name]["card"])
            th_hover = QColor(TOKENS[th_name]["hover"])
            th_card2 = QColor(TOKENS[th_name]["card2"])
            assert _wcag_contrast_ratio(pal["title_fg"], th_bg) >= 4.5
            assert _wcag_contrast_ratio(pal["subtitle_fg"], th_bg) >= 4.5
            for backdrop in (QColor(0, 0, 0), QColor(255, 255, 255), th_bg, th_surface):
                assert _wcag_contrast_ratio(pal["badge_fg"], _alpha_composite(pal["badge_bg"], backdrop)) >= 4.5
                assert _wcag_contrast_ratio(pal["resume_fg"], _alpha_composite(pal["resume_bg"], backdrop)) >= 4.5

            # Extract computed QSS colors for Continue Watching cards and verify >= 4.5:1
            _card_qss, go_qss, meta_qss, pb_qss, _x_qss = page._continue_card_styles()
            go_colors = _HEX_LITERAL_RE.findall(go_qss)
            meta_colors = _HEX_LITERAL_RE.findall(meta_qss)
            pb_colors = _HEX_LITERAL_RE.findall(pb_qss)
            assert go_colors and meta_colors and len(pb_colors) >= 2
            assert _wcag_contrast_ratio(QColor(go_colors[0]), th_card) >= 4.5
            assert _wcag_contrast_ratio(QColor(go_colors[0]), th_hover) >= 4.5
            assert _wcag_contrast_ratio(QColor(meta_colors[0]), th_card) >= 4.5
            assert _wcag_contrast_ratio(QColor(meta_colors[0]), th_hover) >= 4.5
            assert _wcag_contrast_ratio(QColor(pb_colors[1]), th_card2) >= 4.5

            # Capture real offscreen 1260x830 screenshot
            pix = page.grab()
            assert not pix.isNull()
            assert pix.width() == 1260 and pix.height() == 830
            out_fp = screen_dir / f"C09_cinema_{th_name}.png"
            assert pix.save(str(out_fp), "PNG") is True
            assert out_fp.is_file() and out_fp.stat().st_size > 15_000
    finally:
        studio_theme.apply(prev_theme, app=qapp)
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)

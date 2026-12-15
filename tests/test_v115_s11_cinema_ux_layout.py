"""COZONE Studio v1.1.5 S11 offline verification suite for Cinema UX & layout upgrades.

Covers:
1. Left-edge text clipping fix (`豆瓣榜单：`) at 100% & 150% scale + balanced >=12px horizontal margins across
   discover, watchlist/history, and sources sub-views.
2. Continue Watching strip upgrades: real cached poster thumbnails, async cache-miss refresh, graceful emblem
   fallback, low-signal click filtering (while keeping full history in history tab), and >=96% multi-episode
   series badge (`看至第X集 · 可续下一集`).
3. Quick actions (`管理历史` -> history tab, `重置筛选` visibility/reset) and `_ep_scroll` active episode
   auto-scroll into view.
4. Wave-2 `window.py` left-rail `播放` linkage API: `has_active_playback_or_item()` and
   `activate_or_resume_playback()`.
5. Static guards: zero `#hex` QSS in `page_cinema.py`, `setToolTip <= 20` non-whitespace chars, zero forbidden
   disclosure words, pure UTF-8 no-BOM & LF line endings.
"""
from __future__ import annotations

import ast
import importlib.util
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtWidgets import QApplication, QLabel, QProgressBar, QPushButton

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.settings import Settings
from cozone.gui.studio import cinema_poster_wall, cinema_sources_dialog, page_cinema
from cozone.gui.studio.page_cinema import CinemaHubPage
from cozone.gui.studio.theme import studio_theme

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 5) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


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


def _make_series_item(
    key: str,
    title: str,
    *,
    ep_count: int = 12,
    poster_url: str = "",
    year: str = "2026",
) -> CinemaItem:
    eps = tuple(
        PlayEpisode(
            f"第{i:02d}集" if ep_count > 1 else "正片",
            f"https://cdn.example.invalid/{key}/ep{i}.m3u8",
            i - 1,
        )
        for i in range(1, ep_count + 1)
    )
    rt = PlayRoute("极速 · m3u8", "vod_jszy", "极速", eps, quality="1080P")
    return CinemaItem(
        key=key,
        title=title,
        source_id="vod_jszy",
        source_name="极速",
        vod_id=key,
        poster_url=poster_url,
        year=year,
        category="剧集" if ep_count > 1 else "电影",
        remarks=f"共{ep_count}集" if ep_count > 1 else "HD中字",
        routes=(rt,),
    )


def _make_synthetic_qimage(c1: str, c2: str, tag: str) -> QImage:
    img = QImage(336, 464, QImage.Format_ARGB32)
    grad = QLinearGradient(0, 0, 336, 464)
    grad.setColorAt(0.0, QColor(c1))
    grad.setColorAt(1.0, QColor(c2))
    p = QPainter(img)
    p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing, True)
    p.fillRect(img.rect(), grad)
    p.setPen(QColor(255, 255, 255, 56))
    p.drawEllipse(36, 48, 260, 260)
    p.setFont(QFont("Segoe UI", 18, QFont.Bold))
    p.setPen(QColor(248, 250, 252))
    p.drawText(img.rect().adjusted(20, 40, -20, -40), Qt.AlignCenter | Qt.TextWordWrap, tag)
    p.end()
    return cinema_poster_wall._scale_crop_qimage(img, 168, 232)


def _seed_poster(page: CinemaHubPage, url: str, c1: str, c2: str, tag: str) -> None:
    page._poster_cache.put_image(url, _make_synthetic_qimage(c1, c2, tag), dpr=1.0)


def test_left_edge_margins_and_douban_label_unclipped_at_150_scale(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_theme = studio_theme.preference or studio_theme.name
    prev_scale = studio_theme.scale_pct
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    monkeypatch.setattr(page, "_request_poster", lambda _u: None)
    try:
        # 1. Discover content margins updated to (14, 6, 12, 18)
        dm = page._discover_content_lay.contentsMargins()
        assert (dm.left(), dm.top(), dm.right(), dm.bottom()) == (14, 6, 12, 18)

        # 2. Watchlist & history sub-views carry >= 12px balanced horizontal margins
        wlm = page._page_watchlist.layout().contentsMargins()
        assert wlm.left() >= 12 and wlm.right() >= 12
        wl_inner = page._wl_lay.contentsMargins()
        hist_inner = page._hist_lay.contentsMargins()
        assert wl_inner.left() >= 12 and wl_inner.right() >= 12
        assert hist_inner.left() >= 12 and hist_inner.right() >= 12

        # 3. Sources sub-view carries >= 12px balanced horizontal margins
        sm = page.sources_panel.layout().contentsMargins()
        assert sm.left() >= 12 and sm.right() >= 12

        # 4. At 100% and 150% scale, "豆瓣榜单：" stays well clear of scroll viewport left edge
        for scale_pct in (100, 150):
            studio_theme.apply("obsidian", app=qapp, scale=scale_pct)
            page.resize(1280, 820)
            page.show()
            _flush_qt(qapp)

            lbl = page._curated_sub_lbl
            assert lbl.text() == "豆瓣榜单："
            assert lbl.isVisible() is True
            pos_in_vp = lbl.mapTo(page._discover_scroll.viewport(), QPoint(0, 0))
            assert pos_in_vp.x() >= 12, f"scale={scale_pct}: left edge clipped at x={pos_in_vp.x()}"
            assert lbl.width() >= lbl.fontMetrics().horizontalAdvance(lbl.text())
    finally:
        studio_theme.apply(prev_theme, app=qapp, scale=prev_scale)
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


def test_continue_watching_thumbnails_async_refresh_low_signal_filter_and_96pct_badge(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    requested_urls: list[str] = []
    monkeypatch.setattr(page, "_request_poster", lambda u: requested_urls.append(u))
    try:
        page.resize(1280, 820)
        page.show()
        _flush_qt(qapp)

        url_cached = "https://img.example.invalid/poster_cached.png"
        url_miss = "https://img.example.invalid/poster_miss.png"
        _seed_poster(page, url_cached, "#2563eb", "#0f172a", "繁花")

        series_a = _make_series_item("series_a|2024", "繁花", ep_count=30, poster_url=url_cached)
        series_b = _make_series_item("series_b|2025", "三体", ep_count=24, poster_url=url_miss)
        movie_c = _make_series_item("movie_c|2024", "星际穿越", ep_count=1, poster_url="")
        click_low_1 = _make_series_item("click_1|2026", "误触片1", ep_count=12, poster_url="")
        click_low_2 = _make_series_item("click_2|2026", "误触片2", ep_count=12, poster_url="")

        # Seed meaningful entries first, then accidental low-signal test clicks (more recent!)
        page._store.record_progress(
            movie_c,
            route_name="极速 · m3u8",
            episode_index=0,
            episode_name="正片",
            episode_url=movie_c.routes[0].episodes[0].url,
            position_ms=5_880_000,
            duration_ms=6_000_000,  # 98% movie -> must NOT claim 可续下一集
        )
        time.sleep(0.01)
        page._store.record_progress(
            series_b,
            route_name="极速 · m3u8",
            episode_index=3,
            episode_name="第04集",
            episode_url=series_b.routes[0].episodes[3].url,
            position_ms=2_352_000,
            duration_ms=2_400_000,  # 98% multi-episode -> 看至第4集 · 可续下一集
        )
        time.sleep(0.01)
        page._store.record_progress(
            series_a,
            route_name="极速 · m3u8",
            episode_index=2,
            episode_name="第03集",
            episode_url=series_a.routes[0].episodes[2].url,
            position_ms=1_536_000,
            duration_ms=2_400_000,  # 64%
        )
        time.sleep(0.01)
        page._store.record_progress(
            click_low_1,
            route_name="极速 · m3u8",
            episode_index=0,
            episode_name="第01集",
            episode_url=click_low_1.routes[0].episodes[0].url,
            position_ms=3_000,
            duration_ms=2_400_000,  # <15s and pct=1<2 -> low-signal!
        )
        time.sleep(0.01)
        page._store.record_progress(
            click_low_2,
            route_name="极速 · m3u8",
            episode_index=0,
            episode_name="第01集",
            episode_url=click_low_2.routes[0].episodes[0].url,
            position_ms=0,
            duration_ms=2_400_000,  # 0ms -> low-signal!
        )

        page._refresh_watchlist_views()
        _flush_qt(qapp)

        # Home Continue Watching strip filters out the 2 low-signal clicks and keeps the 3 meaningful items
        cards = [
            page._continue_cards_lay.itemAt(i).widget()
            for i in range(page._continue_cards_lay.count())
            if page._continue_cards_lay.itemAt(i).widget() is not None
        ]
        assert len(cards) == 3

        prog_texts = [
            lbl.text()
            for lbl in page._continue_bar.findChildren(QLabel)
            if lbl.objectName() == "cinemaContinueProgressLbl"
        ]
        assert prog_texts == [
            "第03集 · 已看 64%",
            "看至第4集 · 可续下一集",
            "正片 · 已看 98%",
        ]

        # Watchlist/History tab retains ALL 5 entries (unfiltered full history!)
        hist_cards = [
            page._hist_lay.itemAt(i).widget()
            for i in range(page._hist_lay.count())
            if page._hist_lay.itemAt(i).widget() is not None
        ]
        assert len(hist_cards) == 5

        # Thumbnails: card 0 cached poster, card 1 miss -> requested & emblem, card 2 no URL -> emblem
        thumbs = [c.findChild(QLabel, "cinemaContinueThumb") for c in cards]
        assert all(t is not None for t in thumbs)
        assert thumbs[0].property("thumbState") == "poster"
        assert not thumbs[0].pixmap().isNull()
        assert thumbs[1].property("thumbState") == "emblem"
        assert url_miss in requested_urls
        assert thumbs[2].property("thumbState") == "emblem"
        assert "" not in requested_urls
        assert not thumbs[2].pixmap().isNull()

        # Simulate async poster load completion for card 1 -> refreshes thumbnail in-place to real poster!
        page._on_poster_loaded(url_miss, _make_synthetic_qimage("#16a34a", "#052e16", "三体"), b"", 1.0)
        _flush_qt(qapp)
        assert thumbs[1].property("thumbState") == "poster"
        assert not thumbs[1].pixmap().isNull()
        assert thumbs[1].pixmap().deviceIndependentSize().width() == pytest.approx(36.0, abs=1.0)
        assert thumbs[1].pixmap().deviceIndependentSize().height() == pytest.approx(52.0, abs=1.0)

        # When ONLY low-signal entries remain (no meaningful entries), fallback still displays them in the strip
        page._store.clear_all_history()
        page._store.record_progress(
            click_low_1,
            route_name="极速 · m3u8",
            episode_index=0,
            episode_name="第01集",
            episode_url=click_low_1.routes[0].episodes[0].url,
            position_ms=4_000,
            duration_ms=2_400_000,
        )
        page._refresh_continue_bar()
        _flush_qt(qapp)
        fallback_cards = [
            page._continue_cards_lay.itemAt(i).widget()
            for i in range(page._continue_cards_lay.count())
            if page._continue_cards_lay.itemAt(i).widget() is not None
        ]
        assert len(fallback_cards) == 1
        assert page._continue_bar.isVisible() is True
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


def test_quick_actions_manage_history_reset_filters_and_episode_autoscroll(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    monkeypatch.setattr(page, "_request_poster", lambda _u: None)
    try:
        page.resize(1280, 820)
        page.show()
        _flush_qt(qapp)

        # 1. "重置筛选" hidden at defaults; revealed when year/sort/vertical/keyword changes; resets cleanly
        assert page.reset_filters_btn.text() == "重置筛选"
        assert page.reset_filters_btn.isVisible() is False

        page.year_combo.setCurrentIndex(page.year_combo.findData("2026"))
        _flush_qt(qapp)
        assert page.reset_filters_btn.isVisible() is True

        page.reset_filters_btn.click()
        _flush_qt(qapp)
        assert page.year_combo.currentData() == "all"
        assert page.reset_filters_btn.isVisible() is False

        page.sort_combo.setCurrentIndex(page.sort_combo.findData("routes"))
        _flush_qt(qapp)
        assert page.reset_filters_btn.isVisible() is True
        page.reset_discover_filters()
        assert page.sort_combo.currentData() == "default"
        assert page.reset_filters_btn.isVisible() is False

        page.select_vertical("anime")
        _flush_qt(qapp)
        assert page.reset_filters_btn.isVisible() is True
        page.reset_discover_filters()
        assert page._current_vertical == "curated"
        assert page.reset_filters_btn.isVisible() is False

        page.search_edit.setText("沙丘")
        _flush_qt(qapp)
        assert page.reset_filters_btn.isVisible() is True
        page.reset_discover_filters()
        assert page.search_edit.text() == ""
        assert page.reset_filters_btn.isVisible() is False

        # 2. "管理历史" jumps directly to Watchlist -> History tab (index 1)
        item = _make_series_item("ep30|2026", "长剧测试", ep_count=30)
        page._store.record_progress(
            item,
            route_name=item.routes[0].name,
            episode_index=10,
            episode_name="第11集",
            episode_url=item.routes[0].episodes[10].url,
            position_ms=500_000,
            duration_ms=2_400_000,
        )
        page._refresh_continue_bar()
        _flush_qt(qapp)
        assert page.manage_history_btn.isVisible() is True
        page.manage_history_btn.click()
        _flush_qt(qapp)
        assert page._current_section == "cinema_watchlist"
        assert page._watchlist_tabs.currentIndex() == 1

        # 3. Auto-scroll active episode button into view inside _ep_scroll
        monkeypatch.setattr(page.player, "play_episode", lambda *_a, **_kw: True)
        page.open_item(item, auto_play=False)
        page._player_win.resize(1100, 620)
        page._player_win.show()
        page._set_drawer_open(True)
        page._ep_scroll.setFixedHeight(110)
        _flush_qt(qapp)

        page._start_episode(0, 27, resume_ms=0, preflight=False)
        _flush_qt(qapp)

        sb = page._ep_scroll.verticalScrollBar()
        assert sb.maximum() > 0
        assert sb.value() > 0, "Expected _ep_scroll to scroll down to reveal episode 28"
        active_btn = page._active_ep_btn
        assert active_btn is not None
        assert active_btn.objectName() == "cinemaActiveEpBtn"
        btn_top_in_vp = active_btn.mapTo(page._ep_scroll.viewport(), QPoint(0, 0)).y()
        btn_bot_in_vp = btn_top_in_vp + active_btn.height()
        vp_h = page._ep_scroll.viewport().height()
        assert 0 <= btn_top_in_vp and btn_bot_in_vp <= vp_h + 4
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


def test_window_left_rail_playback_linkage_api(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = CinemaHubPage(host)
    monkeypatch.setattr(page, "_request_poster", lambda _u: None)
    monkeypatch.setattr(page, "_hydrate_full_routes_async", lambda _it: None)
    monkeypatch.setattr(page, "_cross_match_current", lambda **_kw: None)
    played: list[tuple[str, int]] = []
    monkeypatch.setattr(
        page.player,
        "play_episode",
        lambda item, _rt, _ep, *, resume_ms=0, **_kw: played.append((item.title, int(resume_ms))) or True,
    )
    try:
        # 1. Cold start with no item & no history
        assert page.has_active_playback_or_item() is False
        assert page.activate_or_resume_playback() is False

        # 2. Only low-signal accidental click -> still refuses to auto-resume
        low_item = _make_series_item("low_click|2026", "误触片段", ep_count=6)
        page._store.record_progress(
            low_item,
            route_name=low_item.routes[0].name,
            episode_index=0,
            episode_name="第01集",
            episode_url=low_item.routes[0].episodes[0].url,
            position_ms=4_000,
            duration_ms=2_400_000,
        )
        assert page.has_active_playback_or_item() is False
        assert page.activate_or_resume_playback() is False
        assert played == []

        # 3. Meaningful entry behind a newer low-signal click -> resumes meaningful entry cleanly!
        good_item = _make_series_item("good_show|2025", "漫长的季节", ep_count=12)
        page._store.record_progress(
            good_item,
            route_name=good_item.routes[0].name,
            episode_index=4,
            episode_name="第05集",
            episode_url=good_item.routes[0].episodes[4].url,
            position_ms=840_000,
            duration_ms=2_700_000,
        )
        time.sleep(0.01)
        page._store.record_progress(
            low_item,
            route_name=low_item.routes[0].name,
            episode_index=0,
            episode_name="第01集",
            episode_url=low_item.routes[0].episodes[0].url,
            position_ms=2_000,
            duration_ms=2_400_000,
        )

        assert page.has_active_playback_or_item() is False
        assert page.activate_or_resume_playback() is True
        _flush_qt(qapp)
        assert page.has_active_playback_or_item() is True
        assert page._cur_item is not None and page._cur_item.title == "漫长的季节"
        assert page._player_win.isVisible() is True
        assert played == [("漫长的季节", 840_000)]

        # 4. Already loaded/active -> raises player window without restarting playback
        present_calls: list[bool] = []
        monkeypatch.setattr(page, "show_player_window", lambda *, activate=None: present_calls.append(bool(activate)))
        assert page.activate_or_resume_playback() is True
        assert len(present_calls) == 1
        assert len(played) == 1
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


def test_page_cinema_zero_hex_qss_tooltips_encoding_and_disclosure_guards() -> None:
    spec = importlib.util.spec_from_file_location("cozone_tools_release_gate", _REPO_ROOT / "tools" / "release_gate.py")
    assert spec is not None and spec.loader is not None
    release_gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release_gate)

    targets = [
        _REPO_ROOT / "cozone" / "gui" / "studio" / "page_cinema.py",
        _REPO_ROOT / "tests" / "test_v115_s11_cinema_ux_layout.py",
    ]
    for fp in targets:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {fp}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {fp}"
        text = raw.decode("utf-8")
        assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"Forbidden disclosure word in {fp}"

    cinema_src = (_REPO_ROOT / "cozone" / "gui" / "studio" / "page_cinema.py").read_text(encoding="utf-8")
    assert _HEX_LITERAL_RE.findall(cinema_src) == [], "Hardcoded #hex color found in page_cinema.py"

    tree = ast.parse(cinema_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip" and node.args:
            arg = node.args[-1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                non_ws = len(re.sub(r"\s+", "", arg.value))
                assert non_ws <= 20, f"Tooltip at L{node.lineno} exceeds 20 non-whitespace chars: {arg.value!r}"

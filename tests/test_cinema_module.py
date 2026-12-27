"""Tests for Workspace Switcher, reusable Cinema Site Framework, Playability Gate & Poster Rendering."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import base64
import json
import os
import threading
import urllib.error
import urllib.request

import pytest

from cozone.core.cinema_models import (
    CinemaCategory,
    CinemaItem,
    CinemaSource,
    PlayEpisode,
    PlayRoute,
    clean_cinema_summary,
    clean_cinema_title,
    detect_quality_badge,
    extract_search_queries,
    make_item_key,
    match_episode_index,
    merge_cinema_items,
    parse_maccms_play_urls,
    title_match_score,
)
import cozone.core.cinema_providers as cinema_providers
from cozone.core.cinema_providers import (
    SITE_ADAPTER_REGISTRY,
    _parse_rrdynb_list_html,
    fetch_playable_catalog_page,
    parse_m3u_playlist,
    rank_sources_by_health,
    record_source_health,
    reset_source_health,
    search_cinema_sources,
)
from cozone.core.cinema_proxy import LocalCinemaProxy, rewrite_m3u8_manifest
from cozone.core.cinema_sources import (
    CinemaSourceStore,
    default_cinema_sources,
    parse_imported_vod_json,
    validate_cinema_endpoint,
)
from cozone.core.cinema_store import CinemaStore


def test_title_cleaning_queries_and_strict_matching():
    assert clean_cinema_title("《空枪》百度云网盘夸克") == "空枪"
    assert extract_search_queries("甜豌豆 第二季 Sweetpea Season 2 (2026)")[0] == "甜豌豆 第二季"
    assert extract_search_queries("美食强人 美食強人 (2026)")[0] == "美食强人"
    assert extract_search_queries("潜伏6 Insidious: Out of the Further (2026)")[0] == "潜伏6"

    # Exact & season-matching scores pass, mismatched season/year rejected
    assert title_match_score("甜豌豆 第二季 Sweetpea Season 2 (2026)", "甜豌豆第二季", target_year="2026", cand_year="2026") >= 90
    assert title_match_score("甜豌豆 第二季 (2026)", "甜豌豆 第一季", target_year="2026", cand_year="2024") == 0
    assert title_match_score("JOJO的奇妙冒险第七季 (2026)", "JOJO的奇妙冒险", target_year="2026", cand_year="2012") == 0
    assert title_match_score("JOJO的奇妙冒险第七季 (2026)", "JOJO的奇妙冒险 第七季", target_year="2026", cand_year="2026") >= 90
    assert title_match_score("三体 (2023)", "三体", target_year="2023", cand_year="2001") == 0
    assert title_match_score("三体 (2023)", "完全无关的电影", target_year="2023", cand_year="2023") == 0


def test_maccms_play_url_parsing_and_merge():
    routes = parse_maccms_play_urls(
        "webplayer$$$fastm3u8",
        "第01集$https://example.com/play/1.html$$$第01集$https://cdn.example.com/ep1/index.m3u8#第02集$https://cdn.example.com/ep2/index.m3u8",
        source_id="src1",
        source_name="极速源",
    )
    assert len(routes) == 1
    assert routes[0].name == "极速源 · fastm3u8"
    assert [e.name for e in routes[0].episodes] == ["第01集", "第02集"]

    a = CinemaItem(
        key=make_item_key("三体 (2023)", "2023"),
        title="三体",
        source_id="s1",
        source_name="源1",
        year="2023",
        routes=routes,
    )
    b = CinemaItem(
        key=make_item_key("三体 1080p", "2023"),
        title="三体",
        source_id="s2",
        source_name="源2",
        year="2023",
        poster_url="https://img.example.com/poster.jpg",
        routes=(
            PlayRoute(
                name="源2 · m3u8",
                source_id="s2",
                source_name="源2",
                episodes=(PlayEpisode("第01集", "https://cdn2.example.com/1.m3u8", 0),),
            ),
        ),
        download_links=("https://pan.quark.cn/s/abc123",),
    )
    merged = merge_cinema_items([a, b])
    assert len(merged) == 1
    assert len(merged[0].routes) == 2
    assert merged[0].poster_url == "https://img.example.com/poster.jpg"
    assert merged[0].download_links == ("https://pan.quark.cn/s/abc123",)


def test_source_validation_json_imports_and_v1_migration(tmp_path):
    assert validate_cinema_endpoint("https://vod.example.com/api.php/provide/vod/")[0] is True
    assert validate_cinema_endpoint("http://127.0.0.1:8080/api")[0] is False
    assert validate_cinema_endpoint("http://192.168.1.10/api")[0] is False
    assert validate_cinema_endpoint("file:///etc/passwd")[0] is False

    # Schema v1 -> v2 migration keeps custom non-example user sources and installs rrdynb primary + resolver pool
    store = CinemaSourceStore(tmp_path)
    store.path.write_text(
        json.dumps({
            "schema": 1,
            "sources": [
                {"id": "archive_public_cinema", "name": "old", "kind": "archive_open", "endpoint": "https://archive.org/advancedsearch.php", "is_builtin": True},
                {"id": "my_custom", "name": "自用极速", "kind": "maccms_json", "endpoint": "https://myvod.example.org/api.php/provide/vod/", "is_builtin": False},
            ],
        }),
        encoding="utf-8",
    )
    migrated = store.load()
    ids = [s.id for s in migrated]
    assert ids[0] == "rrdynb_catalog"
    assert "vod_jszy" in ids
    assert "my_custom" in ids

    raw = json.dumps({
        "api_site": {
            "demo_vod": {"name": "演示极速源", "api": "https://vod.example.com/api.php/provide/vod/"},
            "bad_local": {"name": "非法本地", "api": "http://localhost:9000/api"},
        }
    })
    srcs, errs = parse_imported_vod_json(raw)
    assert len(srcs) == 1
    assert srcs[0].name == "演示极速源"
    assert len(errs) == 1


def test_rrdynb_both_templates_and_m3u_parser():
    assert "rrdynb_catalog" in SITE_ADAPTER_REGISTRY
    assert "maccms_json" in SITE_ADAPTER_REGISTRY

    rr_src = CinemaSource(id="rrdynb_catalog", name="人人电影网", kind="rrdynb_catalog", endpoint="https://www.rrdynb.com")

    # 1. Homepage template (stui-vodlist__thumb with data-original on <a>)
    home_html = (
        '<a class="stui-vodlist__thumb lazyload" href="/movie/2026/1127/62560.html" '
        'title="欢迎来龙餐馆 (2026)" data-original="https://p0.pipi.cn/poster1.jpg"></a>'
    )
    h_items = _parse_rrdynb_list_html(home_html, "https://www.rrdynb.com/", rr_src, "")
    assert len(h_items) == 1
    assert h_items[0].title == "欢迎来龙餐馆"
    assert h_items[0].year == "2026"
    assert h_items[0].poster_url == "https://p0.pipi.cn/poster1.jpg"
    assert h_items[0].category == "电影"

    # 2. List / Search template (<li class="pure-g shadow"> with /plus/view.php?aid=...)
    list_html = (
        '<li class="pure-g shadow">'
        '<div class="pure-u-5-24"><a class="movie-thumbnails" href="/plus/view.php?aid=62559">'
        '<img class="pure-img" src="/static/picture/grey.gif" data-original="https://r2.example.com/p2.jpg" alt="甜豌豆 第二季 Sweetpea Season 2 (2026)" />'
        '</a></div>'
        '<div class="pure-u-19-24"><div class="intro"><h2>'
        '<a title="甜豌豆 第二季 Sweetpea Season 2 (2026)" href="/plus/view.php?aid=62559">甜豌豆 第二季</a>'
        '</h2><p class="brief">2026年热播悬疑剧</p></div></div></li>'
    )
    l_items = _parse_rrdynb_list_html(list_html, "https://www.rrdynb.com/", rr_src, "电视剧")
    assert len(l_items) == 1
    assert l_items[0].poster_url == "https://r2.example.com/p2.jpg"
    assert l_items[0].detail_url == "https://www.rrdynb.com/plus/view.php?aid=62559"
    assert l_items[0].summary == "2026年热播悬疑剧"

    # 3. M3U playlist
    src = CinemaSource(id="m3u1", name="公开测试播单", kind="m3u_playlist", endpoint="https://example.com/list.m3u")
    m3u = (
        "#EXTM3U\n"
        '#EXTINF:-1 tvg-logo="https://img.example.com/a.jpg" group-title="纪录片",宇宙探索\n'
        "https://cdn.example.com/cosmos.m3u8\n"
    )
    items, cats = parse_m3u_playlist(m3u, src)
    assert len(items) == 1 and items[0].playable is True
    assert cats[0].name == "纪录片"


def test_hard_playability_gate_excludes_unplayable_items(monkeypatch):
    rr = CinemaSource(id="rrdynb_catalog", name="人人电影网", kind="rrdynb_catalog", endpoint="https://www.rrdynb.com", role="catalog")
    vod = CinemaSource(id="vod1", name="极速源", kind="maccms_json", endpoint="https://vod.example.com/api", role="both")

    playable_route = (
        PlayRoute("极速源 · m3u8", "vod1", "极速源", (PlayEpisode("第01集", "https://cdn.example.com/1.m3u8", 0),)),
    )

    def _fake_fetch(src, *, category="", page=1, keyword="", **_kw):
        if src.id == "rrdynb_catalog":
            return [
                CinemaItem(key="a|2026", title="有播源电影", source_id=rr.id, source_name=rr.name, year="2026"),
                CinemaItem(key="b|2026", title="无播源未上映片", source_id=rr.id, source_name=rr.name, year="2026"),
            ], []
        if "有播源" in keyword:
            return [
                CinemaItem(key="a|2026", title="有播源电影", source_id=vod.id, source_name=vod.name, year="2026", routes=playable_route),
            ], []
        return [], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _fake_fetch)
    cinema_providers._RESOLVE_CACHE.clear()

    # Browse playability gate: only the playable movie survives; unplayable movie is filtered out!
    items, _cats, filtered = fetch_playable_catalog_page(rr, [rr, vod], category="all", page=1)
    assert [it.title for it in items] == ["有播源电影"]
    assert all(it.playable for it in items)
    assert filtered == 1

    # Search playability gate: strictly zero unplayable items returned
    s_items, _st, s_filtered = search_cinema_sources([rr, vod], "电影", selected_site=rr)
    assert len(s_items) == 1
    assert s_items[0].title == "有播源电影"
    assert s_items[0].playable is True
    assert s_filtered == 1


def test_m3u8_rewrite_ad_filter_and_drm_guard():
    manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXTINF:6.0,\n"
        "seg1.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:5.0,\n"
        "https://ads.other-domain.test/ad1.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\n"
        "seg2.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:4.0,\n"
        "https://ads.other-domain.test/tail_ad.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    rewritten, has_drm = rewrite_m3u8_manifest(
        manifest,
        "https://video.example.com/hls/index.m3u8",
        sign_url_fn=lambda u, is_key=False, is_playlist=False: f"http://127.0.0.1:9999/seg/tok/{'enc.key' if is_key else 'chunk.ts'}?u={u}",
        filter_discontinuity_ads=True,
    )
    assert has_drm is False
    assert "video.example.com/hls/seg1.ts" in rewritten
    assert "video.example.com/hls/seg2.ts" in rewritten
    assert "ads.other-domain.test" not in rewritten
    assert "#EXT-X-ENDLIST" in rewritten

    drm_manifest = (
        '#EXTM3U\n'
        '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://123",KEYFORMAT="com.apple.streamingkeydelivery"\n'
        '#EXTINF:6.0,\nseg1.ts\n'
    )
    _rw, has_drm2 = rewrite_m3u8_manifest(drm_manifest, "https://drm.example.com/index.m3u8", sign_url_fn=lambda u: u)
    assert has_drm2 is True


def test_local_cinema_proxy_range_m3u8_and_signature_guard():
    payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

    class _Upstream(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/index.m3u8":
                body = b"#EXTM3U\n#EXTINF:4.0,\npart.ts\n#EXT-X-ENDLIST\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path in ("/part.ts", "/video.mp4"):
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes=5-14"):
                    chunk = payload[5:15]
                    self.send_response(206)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Range", f"bytes 5-14/{len(payload)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_error(404)

    up = HTTPServer(("127.0.0.1", 0), _Upstream)
    up_port = up.server_address[1]
    threading.Thread(target=up.serve_forever, daemon=True).start()

    proxy = LocalCinemaProxy()
    try:
        m3u8_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/index.m3u8")
        with urllib.request.urlopen(m3u8_url, timeout=5) as resp:
            txt = resp.read().decode("utf-8")
        seg_lines = [ln.strip() for ln in txt.splitlines() if ln.strip().startswith("http://127.0.0.1:")]
        assert len(seg_lines) == 1
        # Must carry an FFmpeg-allowed extension in path before '?'
        assert ".ts?" in seg_lines[0]
        with urllib.request.urlopen(seg_lines[0], timeout=5) as seg_resp:
            assert seg_resp.read() == payload

        tampered = seg_lines[0].split("?")[0] + "?u=http://127.0.0.1:1/secret&sig=deadbeef"
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(tampered, timeout=5)
        assert exc_info.value.code == 403

        mp4_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/video.mp4")
        req = urllib.request.Request(mp4_url, headers={"Range": "bytes=5-14"})
        with urllib.request.urlopen(req, timeout=5) as mp4_resp:
            assert mp4_resp.status == 206
            assert mp4_resp.read() == payload[5:15]
    finally:
        proxy.stop()
        up.shutdown()
        up.server_close()


def test_cinema_store_history_and_watchlist(tmp_path):
    store = CinemaStore(tmp_path)
    item = CinemaItem(
        key="demo|2025",
        title="测试剧集",
        source_id="src1",
        source_name="源1",
        vod_id="42",
        year="2025",
        remarks="更新至第08集",
    )
    store.record_progress(
        item,
        route_name="极速 m3u8",
        episode_index=3,
        episode_name="第04集",
        episode_url="https://cdn.example.com/4.m3u8",
        position_ms=125_000,
        duration_ms=2_700_000,
    )
    prog = store.get_progress(item.key)
    assert prog is not None and prog.episode_index == 3 and prog.position_ms == 125_000
    assert store.toggle_watchlist(item) is True
    assert store.mark_update(item.key, "更新至第10集") is True
    assert store.count_updates() == 1
    store.clear_update_flag(item.key)
    assert store.count_updates() == 0


def test_studio_workspace_switcher_poster_render_and_failover(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_NO_UPDATE_CHECK", "1")

    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QApplication
    from cozone.core.settings import Settings
    import cozone.gui.studio.page_cinema as page_cinema_mod
    from cozone.gui.studio.window import StudioWindow

    route_a = PlayRoute("线路1", "vod_jszy", "极速", (PlayEpisode("第01集", "https://cdn1.example.com/1.m3u8", 0),))
    route_b = PlayRoute("线路2", "vod_ffzy", "非凡", (PlayEpisode("第01集", "https://cdn2.example.com/1.m3u8", 0),))
    sample_items = [
        CinemaItem(
            key="sample1|2026",
            title="欢迎来龙餐馆",
            source_id="rrdynb_catalog",
            source_name="人人电影网",
            year="2026",
            category="电影",
            remarks="可播 · 2 线",
            routes=(route_a, route_b),
        ),
    ]

    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(
        page_cinema_mod,
        "fetch_playable_catalog_page",
        lambda src, all_s, **_kw: (sample_items, [], 0),
    )

    app = QApplication.instance() or QApplication([])
    s = Settings()
    s.out_dir = str(tmp_path)
    win = StudioWindow(s, start_in_tray=False, resume_restored=False)
    try:
        win.resize(1280, 820)
        win.show()
        app.processEvents()

        btn = win.omnibar.workspace_btn
        # v1.1.5 S01: top-left workspace_btn is deduplicated while left nav_rail is visible
        assert win.nav_rail.isVisible() is True
        assert btn.isHidden() is True
        center_in_bar = btn.mapTo(win.omnibar, QPoint(max(1, btn.width() // 2), max(1, btn.height() // 2)))
        assert win.omnibar.is_drag_region(center_in_bar) is True
        rail_btn = win.omnibar.rail_btn
        rail_center = rail_btn.mapTo(win.omnibar, QPoint(rail_btn.width() // 2, rail_btn.height() // 2))
        assert win.omnibar.is_drag_region(rail_center) is False

        # COZONE launches directly into Online Cinema as the default primary home workspace!
        assert win.windowTitle() == "COZONE"
        assert win._current_workspace == "cinema"
        assert win._current_page == "cinema_discover"
        assert win.omnibar._brand_title.text() == "影院"
        assert win.nav_rail.width() <= 72  # Design #02 slim icon+label dock
        assert win.page_cinema is not None
        assert win.page_cinema.src_combo.currentData() == "rrdynb_catalog"
        assert win.page_cinema.year_combo.width() >= 110
        assert hasattr(win.page_cinema, "hero_banner")
        from cozone.gui.studio.theme import studio_theme
        assert studio_theme.token("bg") == "#060608"
        assert studio_theme.token("accent") == "#f4f4f6"

        # Fallback mode when left nav_rail is hidden: workspace_btn + popover switch cleanly
        win.omnibar.set_nav_rail_visible(False)
        app.processEvents()
        assert btn.isHidden() is False
        fb_center = btn.mapTo(win.omnibar, QPoint(btn.width() // 2, btn.height() // 2))
        assert win.omnibar.is_drag_region(fb_center) is False

        btn.click()
        app.processEvents()
        assert win.workspace_popover.isVisible() is True
        assert win.workspace_popover.width() >= 350
        assert win.workspace_popover._MODULES[0][0] == "cinema"
        assert "grab" in [m[0] for m in win.workspace_popover._MODULES]

        # Switch to COZONE 采集 and back to COZONE 影院 cleanly
        win.workspace_popover._item_btns["grab"].click()
        app.processEvents()
        assert win._current_workspace == "grab"
        assert win.omnibar._brand_title.text() == "采集"

        win.omnibar.set_nav_rail_visible(False)
        app.processEvents()
        btn.click()
        app.processEvents()
        win.workspace_popover._item_btns["cinema"].click()
        app.processEvents()
        assert win._current_workspace == "cinema"
        assert win.omnibar.workspace_btn.isHidden() is True
        assert win.page_cinema is not None

        # Populate items & assert non-blank real pixel rendering of _CinemaPosterDelegate + Hero Stage!
        win.page_cinema._show_grid_items(sample_items, "")
        app.processEvents()
        assert win.page_cinema.hero_banner.isVisible() is True
        assert win.page_cinema.hero_banner.current_item() is not None
        assert win.page_cinema.hero_banner.current_item().title == "欢迎来龙餐馆"
        pix = win.page_cinema.grid_view.viewport().grab()
        img = pix.toImage()
        distinct_colors = {
            img.pixelColor(x, y).name()
            for y in range(10, min(img.height(), 280), 8)
            for x in range(10, min(img.width(), 200), 8)
        }
        assert len(distinct_colors) >= 4, f"Poster card painted blank! colors={distinct_colors}"

        # Test automatic failover from route 0 -> route 1 on playback failure
        played_urls: list[str] = []
        monkeypatch.setattr(
            win.page_cinema.player,
            "play_episode",
            lambda item, rt, ep, **_kw: played_urls.append(ep.url) or True,
        )
        win.page_cinema.open_item(sample_items[0], auto_play=False)
        win.page_cinema._start_episode(0, 0, preflight=False)
        assert played_urls == ["https://cdn1.example.com/1.m3u8"]
        win.page_cinema._on_player_failover("timeout")
        assert played_urls == ["https://cdn1.example.com/1.m3u8", "https://cdn2.example.com/1.m3u8"]
        assert win.page_cinema._cur_route_idx == 1

        # Verify click-to-jump seek bar jumps directly to clicked timestamp!
        player = win.page_cinema.player
        jumped: list[int] = []
        player._dur_ms = 1_000_000
        player.seek_slider.setRange(0, 1_000_000)
        player.seek_slider.resize(400, 24)
        player.seek_slider.jump_committed.connect(jumped.append)
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        mid_pt = QPointF(200.0, 12.0)
        ev_down = QMouseEvent(QEvent.MouseButtonPress, mid_pt, mid_pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        ev_up = QMouseEvent(QEvent.MouseButtonRelease, mid_pt, mid_pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
        player.seek_slider.mousePressEvent(ev_down)
        player.seek_slider.mouseReleaseEvent(ev_up)
        app.processEvents()
        assert len(jumped) == 1 and 400_000 <= jumped[0] <= 600_000

        # Verify zero-reparent fullscreen toggle + Esc exit keeps QVideoWidget intact and restores chrome!
        player._ensure_player()
        orig_vw = player._video_widget
        orig_parent = orig_vw.parentWidget() if orig_vw is not None else None
        player.toggle_fullscreen()
        app.processEvents()
        assert win._cinema_fullscreen is True
        assert win.omnibar.isHidden() is True
        assert win.nav_rail.isHidden() is True
        assert player.fs_btn.text() == "退出全屏"
        if orig_vw is not None:
            assert orig_vw.parentWidget() is orig_parent  # NEVER reparented!
        # Esc must exit fullscreen cleanly and restore OmniBar + NavRail
        win._handle_escape()
        app.processEvents()
        assert win._cinema_fullscreen is False
        assert player.is_fullscreen is False
        assert win.omnibar.isHidden() is False
        assert win.nav_rail.isHidden() is False
        assert player.fs_btn.text() == "全屏"

        win.switch_workspace("grab")
        app.processEvents()
        assert win._current_workspace == "grab"
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        app.processEvents()


def test_cinema_discover_controls_stay_compact_and_search_clear_restores_catalog(tmp_path, monkeypatch):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QApplication
    import cozone.gui.studio.page_cinema as page_cinema_mod
    from cozone.gui.studio.theme import studio_theme

    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: tmp_path)
    app = QApplication.instance() or QApplication([])
    studio_theme.bootstrap(app, "obsidian")
    page = page_cinema_mod.CinemaHubPage(None)
    reloads: list[str] = []
    monkeypatch.setattr(page, "_reload_catalog", lambda: reloads.append(page._current_category))
    categories = [
        CinemaCategory(id="all", name="首页推荐"),
        CinemaCategory(id="movie", name="电影"),
        CinemaCategory(id="tv", name="电视剧"),
        CinemaCategory(id="anime", name="动漫"),
        CinemaCategory(id="classic", name="老电影 / 经典"),
        CinemaCategory(id="documentary", name="纪录片"),
        CinemaCategory(id="variety", name="综艺"),
        CinemaCategory(id="music", name="音乐"),
        CinemaCategory(id="history", name="历史"),
        CinemaCategory(id="war", name="战争"),
    ]
    try:
        page._render_categories(categories)
        page.setAttribute(Qt.WA_DontShowOnScreen)
        for width in (860, 1100):
            page.resize(width, 700)
            page.show()
            app.processEvents()

            assert page.search_box.height() == 34
            assert page.search_edit.height() == page.search_btn.height() == 30
            assert page.search_btn.width() == 68
            assert page.search_btn.grab().toImage().pixelColor(6, 15).name() == "#ffffff"
            assert page.src_combo.height() == page.year_combo.height() == page.sort_combo.height() == 32
            cat_right = page._cat_scroll.mapTo(page, QPoint(page._cat_scroll.width(), 0)).x()
            year_left = page.year_combo.mapTo(page, QPoint(0, 0)).x()
            assert cat_right <= year_left
            assert page._cat_scroll.verticalScrollBar().maximum() == 0
            assert all(button.height() == 30 for button in page._category_group.buttons())
            assert page._category_group.buttons()[0].width() <= 90

        buttons = page._category_group.buttons()
        buttons[1].click()
        app.processEvents()
        assert reloads == ["movie"]
        assert [button.isChecked() for button in buttons].count(True) == 1
        assert buttons[1].isChecked() is True

        page._current_keyword = "三体"
        page.search_edit.setText("三体")
        assert page._clear_search_action.isVisible() is True
        page._clear_search_action.trigger()
        app.processEvents()
        assert page.search_edit.text() == ""
        assert page._current_keyword == ""
        assert reloads == ["movie", "movie"]
        assert page._clear_search_action.isVisible() is False

        page.search_edit.setText("https://cdn.example.com/movie.mp4")
        assert page.search_btn.text() == "播放"
        assert page.search_btn.fontMetrics().horizontalAdvance("播放") + 24 <= page.search_btn.width()
        page.search_edit.setText("三体")
        assert page.search_btn.text() == "搜索"

        studio_theme.apply("obsidian", density="relaxed", scale=125)
        page.resize(860, 700)
        app.processEvents()
        assert page.search_edit.height() == page.search_btn.height() == 30
        assert page.search_btn.fontMetrics().horizontalAdvance("搜索") + 24 <= page.search_btn.width()
        assert all(button.height() == 30 for button in page._category_group.buttons())

        studio_theme.apply("alabaster", density="relaxed", scale=125)
        app.processEvents()
        assert page.search_btn.grab().toImage().pixelColor(6, 15).name() == studio_theme.token("accent")
    finally:
        page.shutdown()
        page.deleteLater()
        studio_theme.apply("obsidian", density="comfortable", scale=100)
        app.processEvents()


def test_cinema_v2_episode_alignment_quality_samehost_ads_and_health(tmp_path, monkeypatch):
    # 1. Semantic episode alignment ignores leading trailer/preview offsets
    eps_a = (
        PlayEpisode("先导预告", "https://cdn1.example.com/pv.m3u8", 0),
        PlayEpisode("第01集", "https://cdn1.example.com/1.m3u8", 1),
        PlayEpisode("第02集", "https://cdn1.example.com/2.m3u8", 2),
    )
    eps_b = (
        PlayEpisode("EP1", "https://cdn2.example.com/1.m3u8", 0),
        PlayEpisode("EP2", "https://cdn2.example.com/2.m3u8", 1),
    )
    assert match_episode_index(eps_b, eps_a[1], fallback_idx=1) == 0
    assert match_episode_index(eps_b, eps_a[2], fallback_idx=2) == 1

    # 2. Quality badge ranking & summary SEO cleanup
    assert detect_quality_badge("4K 蓝光")[0] > detect_quality_badge("1080P 中字")[0] > detect_quality_badge("TC抢先版")[0]
    assert clean_cinema_summary("精彩剧情简介。资源下载：夸克网盘链接") == "精彩剧情简介。"

    # 3. Same-host discontinuity ad-block filtering preserves main segments & #EXT-X-ENDLIST
    same_host_m3u8 = (
        "#EXTM3U\n"
        "#EXTINF:6.0,\n/vod/main/001.ts\n"
        "#EXTINF:6.0,\n/vod/main/002.ts\n"
        "#EXTINF:6.0,\n/vod/main/003.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:5.0,\n/adjump/promo01.ts\n"
        "#EXTINF:5.0,\n/adjump/promo02.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\n/vod/main/004.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    rw, has_drm = rewrite_m3u8_manifest(
        same_host_m3u8,
        "https://cdn.samehost.test/vod/main/index.m3u8",
        sign_url_fn=lambda u, is_key=False, is_playlist=False: u,
        filter_discontinuity_ads=True,
    )
    assert has_drm is False
    assert "/vod/main/001.ts" in rw and "/vod/main/004.ts" in rw
    assert "/adjump/promo01.ts" not in rw
    assert "#EXT-X-ENDLIST" in rw

    # 4. Dynamic health ranking + 3-fail circuit-breaker demotion
    reset_source_health()
    s_slow = CinemaSource("s_slow", "慢源", "maccms_json", "https://slow.example.com/api")
    s_fast = CinemaSource("s_fast", "快源", "maccms_json", "https://fast.example.com/api")
    s_dead = CinemaSource("s_dead", "挂源", "maccms_json", "https://dead.example.com/api")
    record_source_health("s_slow", ok=True, latency_ms=1800)
    record_source_health("s_fast", ok=True, latency_ms=220)
    for _ in range(3):
        record_source_health("s_dead", ok=False, latency_ms=5000)
    ranked = [s.id for s in rank_sources_by_health([s_slow, s_dead, s_fast])]
    assert ranked == ["s_fast", "s_slow", "s_dead"]
    reset_source_health()

    # 5. Hot Aggregator + streaming search on_batch + deduplication
    assert "hot_aggregator" in SITE_ADAPTER_REGISTRY
    hot = CinemaSource("hot_aggregator", "热播聚合", "hot_aggregator", "https://fast.example.com/api", role="catalog")
    vod_a = CinemaSource("vod_a", "源A", "maccms_json", "https://a.example.com/api", role="both")
    vod_b = CinemaSource("vod_b", "源B", "maccms_json", "https://b.example.com/api", role="both")
    rt_a = (PlayRoute("源A · m3u8", "vod_a", "源A", (PlayEpisode("第01集", "https://a.example.com/1.m3u8", 0),), quality="1080P"),)
    rt_b = (PlayRoute("源B · m3u8", "vod_b", "源B", (PlayEpisode("第01集", "https://b.example.com/1.m3u8", 0),), quality="高清"),)

    def _fake_cat(src, *, category="", page=1, keyword="", **_kw):
        if src.id == "vod_a":
            return [CinemaItem("frieren|2026", "葬送的芙莉莲 第二季", "vod_a", "源A", year="2026", category="动漫", routes=rt_a)], []
        if src.id == "vod_b":
            return [CinemaItem("frieren|2026", "葬送的芙莉莲 第二季", "vod_b", "源B", year="2026", category="动漫", routes=rt_b)], []
        return [], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _fake_cat)
    agg_items, agg_cats, _filt = fetch_playable_catalog_page(hot, [hot, vod_a, vod_b], category="anime", page=1)
    assert len(agg_cats) >= 4
    assert len(agg_items) == 1 and len(agg_items[0].routes) == 2

    batches: list[int] = []
    s_items, _st, _sf = search_cinema_sources(
        [hot, vod_a, vod_b],
        "芙莉莲",
        selected_site=hot,
        on_batch=lambda items_b, dn, tn: batches.append(len(items_b)),
    )
    assert len(s_items) == 1 and len(s_items[0].routes) == 2
    assert batches and batches[-1] == 1

    # 6. CinemaStore series_prefs & clear_all_history + CinemaSourceStore subscriptions
    st = CinemaStore(tmp_path)
    saved_p = st.save_series_prefs("frieren|2026", skip_intro_sec=90, skip_outro_sec=85, playback_rate=1.5, aspect_mode="fill")
    assert saved_p["skip_intro_sec"] == 90 and saved_p["aspect_mode"] == "fill"
    assert st.get_series_prefs("frieren|2026")["skip_outro_sec"] == 85
    st.clear_all_history()
    assert st.list_history() == []

    sstore = CinemaSourceStore(tmp_path)
    sstore.save_subscriptions(["https://subs.example.com/vod.json"])
    assert sstore.load_subscriptions() == ["https://subs.example.com/vod.json"]
    assert any(s.id == "hot_aggregator" for s in sstore.load())


@pytest.mark.parametrize(
    ("url", "referer"),
    [
        ("https://img9.doubanio.com/view/photo/s_ratio_poster/public/p.jpg", "https://movie.douban.com/"),
        ("https://img1.doubanio.com/view/photo/s_ratio_poster/public/p.jpg?x=1", "https://movie.douban.com/"),
        ("https://www.rrdynb.com/poster.jpg", "https://www.rrdynb.com/"),
        ("https://poster.example.com/doubanio.com.jpg", None),
        ("https://douban.com.example.com/poster.jpg", None),
    ],
)
def test_cinema_poster_referers_are_host_scoped(url, referer):
    from cozone.gui.studio.page_cinema import _poster_request_headers

    headers = _poster_request_headers(url)
    assert headers.get("Referer") == referer
    assert headers["Accept"].startswith("image/")


def test_cinema_douban_poster_download_sends_referer(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    import cozone.gui.studio.page_cinema as page_cinema_mod
    from cozone.gui.studio.page_cinema import CinemaHubPage

    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: tmp_path)
    app = QApplication.instance() or QApplication([])
    pg = CinemaHubPage(None)
    calls = []
    loaded = []
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )

    class Response:
        status_code = 200
        content = png

        def close(self):
            pass

    class Session:
        def get(self, url, *, headers, timeout, stream):
            calls.append((url, headers, timeout, stream))
            return Response()

    class ImmediatePool:
        def submit(self, job):
            job()

    monkeypatch.setattr(pg, "_proxy_addr", lambda: None)
    monkeypatch.setattr(pg, "_get_poster_session", lambda _proxy: Session())
    monkeypatch.setattr(pg, "_poster_pool", ImmediatePool())
    pg._poster_ready.connect(lambda url, image, raw, dpr: loaded.append((url, image, raw)))
    url = "https://img9.doubanio.com/view/photo/s_ratio_poster/public/p.jpg"
    try:
        pg._request_poster(url)
        app.processEvents()
        assert calls and calls[0][1]["Referer"] == "https://movie.douban.com/"
        assert loaded and not loaded[0][1].isNull()
        assert pg._poster_cache.get(url) is not None
        assert not pg._poster_cache.is_failed(url)
    finally:
        pg.shutdown()
        pg.close()
        pg.deleteLater()
        app.processEvents()


def test_cinema_v2_gui_chunks_widescreen_and_non_destructive_cross_match(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    import cozone.gui.studio.page_cinema as page_cinema_mod
    from cozone.gui.studio.page_cinema import CinemaHubPage

    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: tmp_path)
    app = QApplication.instance() or QApplication([])
    pg = CinemaHubPage(None)
    try:
        eps_65 = tuple(PlayEpisode(f"第{i:02d}集", f"https://cdn1.example.com/{i}.m3u8", i - 1) for i in range(1, 66))
        eps_rt2 = tuple(PlayEpisode(f"第{i:02d}集", f"https://cdn2.example.com/{i}.m3u8", i - 1) for i in range(1, 11))
        rt1 = PlayRoute("索尼 · snm3u8", "vod_suoni", "索尼", eps_65, quality="1080P", latency_ms=280)
        rt2 = PlayRoute("极速 · jsm3u8", "vod_jszy", "极速", eps_rt2, quality="1080P", latency_ms=320)
        item = CinemaItem("long|2026", "长篇测试番", "rrdynb_catalog", "人人电影网", year="2026", routes=(rt1,))

        pg.open_item(item, auto_play=False)
        app.processEvents()
        # 65 episodes should automatically render 3 chunk buttons (1-30, 31-60, 61-65)
        assert pg._ep_chunk_bar.isHidden() is False
        assert pg._ep_chunk_flow.count() == 3
        assert pg._ep_flow.count() == 30

        # Non-destructive route merge appends rt2 without resetting active route index
        pg._cur_route_idx = 0
        added = pg._merge_extra_routes_preserving_playback((rt2,), announce=False)
        assert added == 1
        assert pg.route_combo.count() == 2
        assert pg.route_combo.currentIndex() == 0

        # Widescreen collapses right panel in windowed mode
        pg.player.widescreen_btn.setChecked(True)
        app.processEvents()
        assert pg._watch_side.isHidden() is True
        pg.player.widescreen_btn.setChecked(False)
        app.processEvents()
        assert pg._watch_side.isHidden() is False

        # Poster negative cache works cleanly
        pg._poster_cache.mark_failed("https://dead.example.com/404.jpg")
        assert pg._poster_cache.is_failed("https://dead.example.com/404.jpg") is True
    finally:
        pg.shutdown()
        pg.close()
        pg.deleteLater()
        app.processEvents()


def test_cinema_v3_wal_prewarm_diagnostics_smart_resume_and_decoupling(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    import sqlite3
    import cozone.gui.studio.page_cinema as page_cinema_mod
    from cozone.gui.studio.page_cinema import CinemaHubPage
    from cozone.core.cinema_providers import clear_cinema_caches, collect_cinema_diagnostics

    # 1. SQLite WAL mode active on CinemaStore
    st = CinemaStore(tmp_path)
    with sqlite3.connect(str(st.db_path)) as conn:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    assert mode == "wal"

    # 2. Diagnostics & cache cleanup
    pdir = tmp_path / "cinema_posters"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "a.img").write_bytes(b"1234567890")
    diag = collect_cinema_diagnostics(default_cinema_sources(), tmp_path)
    assert diag["poster_files"] == 1 and diag["enabled_sources"] >= 10
    removed, _freed = clear_cinema_caches(tmp_path)
    assert removed >= 1 and not (pdir / "a.img").exists()

    # 3. Studio engine_host & app.py exit teardown must not crash when retired legacy GUI modules are excluded
    src_text = (
        page_cinema_mod.Path(__file__).resolve().parents[1]
        / "cozone"
        / "gui"
        / "studio"
        / "engine_host.py"
    ).read_text(encoding="utf-8")
    assert "from ..library_dialog import" not in src_text
    assert "from ..mw_subscriptions import" not in src_text
    app_src = (
        page_cinema_mod.Path(__file__).resolve().parents[1]
        / "cozone"
        / "gui"
        / "app.py"
    ).read_text(encoding="utf-8")
    assert "except ImportError:" in app_src and "drain_pending_dialogs = None" in app_src

    # 4. Smart >95% watched resume automatically advances to Episode 2 + Year filter + Batch cache
    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: tmp_path)
    app = QApplication.instance() or QApplication([])
    pg = CinemaHubPage(None)
    try:
        eps = (
            PlayEpisode("第01集", "https://cdn.example.com/1.m3u8", 0),
            PlayEpisode("第02集", "https://cdn.example.com/2.m3u8", 1),
        )
        rt = PlayRoute("极速 · m3u8", "vod_jszy", "极速", eps, quality="1080P")
        item = CinemaItem("smart|2026", "智能续播剧", "rrdynb_catalog", "人人电影网", year="2026", routes=(rt,))
        pg._store.record_progress(
            item,
            route_name=rt.name,
            episode_index=0,
            episode_name="第01集",
            episode_url=eps[0].url,
            position_ms=970_000,
            duration_ms=1_000_000,
        )
        pg.open_item(item, auto_play=False)
        app.processEvents()
        # Because episode 0 was 97% watched, smart resume advances to episode 1!
        assert pg._cur_ep_idx == 1

        # Batch cache handoff emits remaining episodes from current index
        emitted_links: list[str] = []
        pg.download_links_requested.connect(emitted_links.append)
        pg._batch_download_episodes()
        assert emitted_links == ["https://cdn.example.com/2.m3u8"]

        # Year filter works client-side
        it_2026 = CinemaItem("y26|2026", "新片", "vod_jszy", "极速", year="2026", routes=(rt,))
        it_2020 = CinemaItem("y20|2020", "老片", "vod_jszy", "极速", year="2020", routes=(rt,))
        pg._show_grid_items([it_2026, it_2020], "")
        pg.year_combo.setCurrentIndex(pg.year_combo.findData("2026"))
        app.processEvents()
        assert pg.grid_model.rowCount() == 1
        assert pg.grid_model.item_at(0).title == "新片"

        # 5. Cinema 4.0: Trad->Simp folding, search history, volume/mute persistence, friendly error card & collapsible add drawer
        assert title_match_score("進擊的巨人", "进击的巨人") >= 90
        assert title_match_score("美食強人 (2026)", "美食强人", target_year="2026", cand_year="2026") >= 90

        pg._store.record_search("葬送的芙莉莲")
        pg._store.record_search("三体")
        assert pg._store.list_recent_searches()[:2] == ["三体", "葬送的芙莉莲"]

        saved_v = pg._store.save_series_prefs("_global_", volume=62, muted=True)
        assert saved_v["volume"] == 62 and saved_v["muted"] is True
        pg.player.apply_series_prefs(pg._store.get_series_prefs("_global_"))
        assert pg.player.vol_slider.value() == 62
        assert pg.player.mute_btn.isChecked() is True

        # Friendly error recovery card & collapsible sources add drawer
        pg.player.show_friendly_error("线路拥堵", "请重试")
        assert pg.player._stage_stack.currentWidget() is pg.player._error_card
        assert pg.sources_panel._add_card.isHidden() is True
        pg.sources_panel.toggle_add_btn.setChecked(True)
        assert pg.sources_panel._add_card.isHidden() is False
    finally:
        pg.shutdown()
        pg.close()
        pg.deleteLater()
        app.processEvents()


def test_cinema_full_page_scroll_and_infinite_autoload(tmp_path, monkeypatch):
    import time
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    import cozone.gui.studio.page_cinema as page_cinema_mod
    from cozone.gui.studio.page_cinema import CinemaHubPage

    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: tmp_path)
    rt = PlayRoute("极速 · m3u8", "vod_jszy", "极速", (PlayEpisode("第01集", "https://cdn.example.com/1.m3u8", 0),), quality="1080P")
    page1 = [CinemaItem(f"p1_{i}|2026", f"第一页影片 {i}", "rrdynb_catalog", "人人电影网", year="2026", routes=(rt,)) for i in range(18)]
    page2 = [CinemaItem(f"p2_{i}|2026", f"第二页影片 {i}", "rrdynb_catalog", "人人电影网", year="2026", routes=(rt,)) for i in range(6)]
    calls: list[int] = []

    def _fake_fetch(_src, _all, *, page=1, **_kw):
        calls.append(int(page))
        return (page2 if int(page) >= 2 else page1), [], 0

    monkeypatch.setattr(page_cinema_mod, "fetch_playable_catalog_page", _fake_fetch)

    app = QApplication.instance() or QApplication([])
    pg = CinemaHubPage(None)
    try:
        pg.resize(1240, 820)
        pg.show()
        pg._loaded_once = True
        pg._show_grid_items(page1, "")
        app.processEvents()

        # v1.4.0 D04: native virtualized QListView with internal scrollbar + automatic page-2 autoload
        assert pg.grid_view.verticalScrollBarPolicy() == Qt.ScrollBarAsNeeded
        assert pg.grid_view.uniformItemSizes() is True
        sb = pg.grid_view.verticalScrollBar()
        if sb.maximum() <= 0:
            sb = pg._discover_scroll.verticalScrollBar()
        assert sb.maximum() > 50

        # Scrolling near the bottom automatically triggers loading page 2 without manual pagination clicks!
        sb.setValue(sb.maximum())
        for _ in range(40):
            app.processEvents()
            if pg.grid_model.rowCount() >= 24:
                break
            time.sleep(0.02)
        assert 2 in calls
        assert pg.grid_model.rowCount() == 24
    finally:
        pg.shutdown()
        pg.close()
        pg.deleteLater()
        app.processEvents()

"""Tests for v1.2.0 global live TV, Radio & Webcam categories integration."""
from __future__ import annotations

from pathlib import Path
import time
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QPushButton

from cozone.core import famelack_catalog as fl
from cozone.core.live_catalog import (
    GLOBAL_PUBLIC_SOURCES,
    LiveCatalogError,
    LiveChannel,
    load_source,
    parse_m3u,
    validate_public_http_url,
)
from cozone.core.live_epg import LiveEpgService
from cozone.core.live_health import LiveHealthStore
from cozone.core.live_sources_store import LiveCustomSourceStore
from cozone.gui.studio.page_live import DEFAULT_LIVE_SOURCE_KEY, LiveHubPage
from cozone.gui.studio.window import _LIVE_NAV_ITEMS, _LIVE_NAV_KEYS, _SHORT_NAV_LABELS
from tests.qt_helpers import qapp as _qapp

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def live_page(request, tmp_path):
    _qapp(request)
    page = LiveHubPage(
        None,
        health_store=LiveHealthStore(tmp_path / "health.json"),
        custom_source_store=LiveCustomSourceStore(tmp_path / "custom.json"),
        epg_service=LiveEpgService(),
        prefs_path=tmp_path / "prefs.json",
        auto_probe=False,
    )
    yield page
    page.shutdown()
    page.deleteLater()


def test_bundled_famelack_resource_counts_and_spec_registration() -> None:
    res_path = REPO_ROOT / "cozone" / "resources" / "famelack_catalog.json.xz"
    assert res_path.is_file()
    # Compact compressed archive should stay well below 2.5 MiB.
    assert 500_000 < res_path.stat().st_size < 2_500_000

    summary = fl.get_famelack_summary_counts()
    assert summary["tv"] == 7392
    assert summary["radio"] == 26498
    assert summary["webcams"] == 3812
    assert summary["total"] == 37702
    assert summary["categories"] == 78

    for mode, expected_cats in (("tv", 29), ("radio", 29), ("webcams", 20)):
        counts = fl.get_famelack_category_counts(mode)
        assert len(counts) - 1 == expected_cats
        assert all(v > 0 for v in counts.values()), f"Empty category in {mode}: {counts}"

    for spec_name in ("COZONE.spec", "COZONE-macos.spec"):
        text = (REPO_ROOT / spec_name).read_text(encoding="utf-8")
        assert "cozone/resources/famelack_catalog.json.xz" in text


def test_all_bundled_channels_public_urls_regions_and_backup_roundtrip() -> None:
    forbidden_regions = {"中国台湾", "中国香港", "中国澳门"}
    multi_line_sample: LiveChannel | None = None
    webcam_sample: LiveChannel | None = None
    seen_keys: set[str] = set()

    for mode in ("tv", "radio", "webcams"):
        channels = fl.get_famelack_channels(mode, "all")
        assert channels
        for ch in channels:
            assert ch.key not in seen_keys
            seen_keys.add(ch.key)
            assert ch.country not in forbidden_regions
            assert validate_public_http_url(ch.url, resolve_dns=False) == ch.url
            for bu in ch.backup_urls:
                assert validate_public_http_url(bu, resolve_dns=False) == bu
            if multi_line_sample is None and ch.backup_urls:
                multi_line_sample = ch
            if mode == "webcams":
                assert ch.source_type == "youtube_live"
                if webcam_sample is None:
                    webcam_sample = ch
            else:
                assert ch.source_type in {"hls", "stream", "youtube_live"}

    assert multi_line_sample is not None
    assert webcam_sample is not None
    restored = LiveChannel.from_dict(multi_line_sample.to_dict())
    assert restored == multi_line_sample
    assert isinstance(restored.backup_urls, tuple)
    assert restored.backup_urls == multi_line_sample.backup_urls

    # Localization spot checks
    assert fl.localize_famelack_country("cn") == "中国大陆"
    assert fl.localize_famelack_country("tw") == "台湾"
    assert fl.localize_famelack_country("hk") == "香港"
    assert fl.localize_famelack_country("mo") == "澳门"
    assert fl.localize_famelack_country("uk") == "英国"
    assert fl.localize_famelack_country("gb") == "英国"
    assert fl.localize_famelack_country("jp") == "日本"


def test_youtube_nocookie_classified_as_youtube_live_and_global_sources_order() -> None:
    m3u = (
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="Webcams",Mt Fuji Live\n'
        "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ\n"
    )
    parsed = parse_m3u(m3u, provider="Test")
    assert len(parsed) == 1
    assert parsed[0].source_type == "youtube_live"

    # Existing index 0 / 1 contracts must never shift.
    assert GLOBAL_PUBLIC_SOURCES[0].key == "featured"
    assert GLOBAL_PUBLIC_SOURCES[1].key == "tw"
    keys = [s.key for s in GLOBAL_PUBLIC_SOURCES]
    assert {"famelack-tv", "famelack-radio", "famelack-webcams"} <= set(keys)


def test_famelack_online_parser_filters_ssrf_and_falls_back_offline(monkeypatch) -> None:
    payload = [
        {
            "nanoid": "pub1",
            "name": "Public News HD",
            "country": "jp",
            "languages": ["jpn", "eng"],
            "sources": {
                "streams": [
                    "http://127.0.0.1:8080/private.m3u8",
                    "https://example.com/live/main.m3u8",
                    "https://backup.example.com/live/alt.m3u8",
                ],
                "youtube": ["file:///etc/passwd"],
            },
            "isGeoBlocked": True,
        },
        {
            "nanoid": "priv_only",
            "name": "Private Only",
            "country": "us",
            "languages": ["eng"],
            "sources": {"streams": ["http://192.168.1.5/stream.m3u8"], "youtube": []},
            "isGeoBlocked": False,
        },
    ]
    parsed = fl.parse_famelack_json_items(payload, mode="tv", category_slug="news")
    assert len(parsed) == 1
    ch = parsed[0]
    assert ch.key == "fl-tv-pub1"
    assert ch.url == "https://example.com/live/main.m3u8"
    assert ch.backup_urls == ("https://backup.example.com/live/alt.m3u8",)
    assert ch.country == "日本"
    assert ch.category == "新闻"
    assert ch.availability == "proxy_recommended"
    assert "日语" in ch.language and "英语" in ch.language

    # Reject unknown mode/category before any network call
    with pytest.raises(LiveCatalogError):
        fl.fetch_famelack_category_online("invalid_mode", "all")
    with pytest.raises(LiveCatalogError):
        fl.fetch_famelack_category_online("tv", "../evil")

    # Online fetch success path via mocked fetch_document
    import json

    called_urls: list[str] = []

    def fake_fetch(url, **_kwargs):
        called_urls.append(url)
        return SimpleNamespace(status=200, body=json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(fl, "fetch_document", fake_fetch)
    online_chs = fl.fetch_famelack_category_online("tv", "news")
    assert called_urls == ["https://data.famelack.com/tv/categories/news.json"]
    assert len(online_chs) == 1 and online_chs[0].key == "fl-tv-pub1"

    # Online failure falls back to bundled snapshot cleanly via load_source
    def failing_fetch(_url, **_kwargs):
        raise OSError("network down")

    monkeypatch.setattr(fl, "fetch_document", failing_fetch)
    fb_src = next(s for s in GLOBAL_PUBLIC_SOURCES if s.key == "famelack-webcams")
    fallback_chs = load_source(fb_src)
    assert len(fallback_chs) == 3812


def test_live_page_modes_categories_filtering_and_perf(live_page: LiveHubPage) -> None:
    # Default startup preserves curated mode & jp region source
    assert live_page._catalog_mode == "curated"
    assert live_page.source_region_combo.currentData() == DEFAULT_LIVE_SOURCE_KEY
    assert live_page._famelack_cat_wrap.isHidden() is True
    assert live_page._region_row_wrap.isHidden() is False

    emitted_modes: list[str] = []
    live_page.live_nav_mode_changed.connect(emitted_modes.append)

    # 1. Switch to Global TV (all 29 categories + 7,392 channels)
    live_page.show_famelack_mode("tv", "all")
    assert live_page._catalog_mode == "tv"
    assert live_page._famelack_cat_wrap.isHidden() is False
    assert live_page._region_row_wrap.isHidden() is True
    assert live_page.famelack_category_combo.count() == 30  # all + 29 categories
    assert len(live_page._channels) == 7392
    assert emitted_modes[-1] == "live_tv"

    # Priority countries appear near the top of country_combo
    top_countries = [live_page.country_combo.itemData(i) for i in range(1, min(8, live_page.country_combo.count()))]
    assert "中国大陆" in top_countries
    assert "日本" in top_countries

    # Category combo exposes fine-grained TV categories and filters accurately
    movies_idx = live_page.category_combo.findData("电影")
    assert movies_idx > 0
    live_page.category_combo.setCurrentIndex(movies_idx)
    assert len(live_page._visible_channels) == fl.get_famelack_category_counts("tv")["movies"]
    assert all("电影" in (ch.group or ch.category) for ch in live_page._visible_channels)

    # Selecting a specific category via famelack_category_combo loads that exact slice
    news_idx = live_page.famelack_category_combo.findData("top-news")
    assert news_idx > 0
    live_page.famelack_category_combo.setCurrentIndex(news_idx)
    assert len(live_page._channels) == fl.get_famelack_category_counts("tv")["top-news"]
    assert live_page._channel_model.row_at(0).category_label == "头条新闻"

    # 2. Switch to Global Radio (26,498 stations) — verify fast filtering
    t0 = time.perf_counter()
    live_page.show_famelack_mode("radio", "all")
    elapsed = time.perf_counter() - t0
    assert live_page.famelack_category_combo.count() == 30  # all + 29 radio categories
    assert len(live_page._channels) == 26498
    assert elapsed < 4.0, f"Loading 26,498 radio stations took too long: {elapsed:.2f}s"
    assert emitted_modes[-1] == "live_radio"

    live_page.show_famelack_mode("radio", "jazz")
    assert len(live_page._channels) == fl.get_famelack_category_counts("radio")["jazz"]
    assert live_page._channels[0].source_type in {"stream", "hls"}

    # 3. Switch to Global Webcams (20 categories + 3,812 cameras)
    live_page.show_famelack_mode("webcams", "space")
    assert live_page.famelack_category_combo.count() == 21  # all + 20 webcam categories
    assert len(live_page._channels) == fl.get_famelack_category_counts("webcams")["space"]
    assert all(ch.source_type == "youtube_live" for ch in live_page._channels)
    assert live_page._channel_model.row_at(0).category_label == "太空视角"
    assert emitted_modes[-1] == "live_webcams"

    # 4. Return to curated home view cleanly
    live_page.show_home_view()
    assert live_page._catalog_mode == "curated"
    assert live_page._region_row_wrap.isHidden() is False
    assert live_page._famelack_cat_wrap.isHidden() is True
    assert emitted_modes[-1] == "live_home"


def test_live_page_directory_78_category_chips_and_global_search(live_page: LiveHubPage) -> None:
    # Open Tab 1 (来源目录) to build directory cards including all 78 category chips
    live_page.show_sources_view()
    assert live_page._dir_tab_btn.text() == "来源目录"
    assert len(live_page._famelack_dir_category_btns) == 78

    # Verify zero colored emojis on ANY QPushButton inside LiveHubPage
    forbidden_emoji = ("⬇", "📺", "📡", "⚡", "🌐")
    for btn in live_page.findChildren(QPushButton):
        txt = btn.text() or ""
        for ch in forbidden_emoji:
            assert ch not in txt, f"Forbidden emoji {ch!r} in button {txt!r}"

    # Clicking a category chip jumps back to Tab 0 with that exact mode & category loaded
    btn = live_page._famelack_dir_category_btns[("webcams", "animals")]
    btn.click()
    assert live_page._side_stack.currentIndex() == 0
    assert live_page._catalog_mode == "webcams"
    assert live_page._famelack_category_slug == "animals"
    assert len(live_page._channels) == fl.get_famelack_category_counts("webcams")["animals"]

    # Global search finds matches across bundled Famelack TV, Radio, and Webcams
    live_page.show_home_view()
    live_page.search_edit.setText("太空视角")
    live_page.search_all_catalogs()
    assert len(live_page._visible_channels) >= 20
    assert any(ch.key.startswith("fl-webcams-") for ch in live_page._visible_channels)

    # Loading a famelack LiveSource through load_source synchronizes mode UI
    tv_src = next(s for s in GLOBAL_PUBLIC_SOURCES if s.key == "famelack-tv")
    live_page.load_source(tv_src)
    assert live_page._catalog_mode == "tv"
    assert len(live_page._channels) == 7392


def test_live_webcam_playback_status_and_nav_rail_contract(live_page: LiveHubPage, monkeypatch) -> None:
    from cozone.core.live_youtube_resolver import YouTubeLiveResolveResult

    # Verify StudioWindow nav rail order preserves Ctrl+2 -> live_fav and adds global live entries
    nav_keys = [k for k, _l, _i in _LIVE_NAV_ITEMS]
    assert nav_keys[:3] == ["live_home", "live_fav", "live_sources"]
    assert nav_keys[3:] == ["live_tv", "live_radio", "live_webcams"]
    assert {"live_tv", "live_radio", "live_webcams"} <= _LIVE_NAV_KEYS
    for k in ("live_tv", "live_radio", "live_webcams"):
        assert k in _SHORT_NAV_LABELS
        assert "发现" not in _SHORT_NAV_LABELS[k]

    # Verify webcam youtube_live playback resolves purely natively with ZERO embedded browser
    assert not hasattr(live_page, "_browser")
    assert not hasattr(live_page, "open_official")
    resolved_urls: list[str] = []

    def _fake_resolve(url, **kwargs):
        resolved_urls.append(url)
        return YouTubeLiveResolveResult(ok=False, offline=True, error="该实景/直播当前未开播或已结束")

    monkeypatch.setattr("cozone.gui.studio.page_live.resolve_youtube_live_hls", _fake_resolve)

    cam = fl.get_famelack_channels("webcams", "space")[0]
    assert cam.source_type == "youtube_live"
    live_page.play_channel(cam)
    assert "正在解析实景直播流" in live_page.status_lbl.text() or "未开播" in live_page.status_lbl.text()
    assert live_page.stage.currentWidget() is live_page.placeholder

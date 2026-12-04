"""COZONE v1.0.0 offline regression suite for Global Live TV & EPG sources.

Strictly 100% offline (zero public network or DNS calls):
1. Regional channel inventories (`jp`, `tw`, `hk`, `mo`, `cn`, `kr`, `sg`, `my`,
   `us`, `gb`/`uk`, `eu`, `ca_au`, `news`, `documentary`, `music`, `radio`),
   unique keys, dead-link purge, `STANDARD_LIVE_CATEGORIES`, and default `"jp"`.
2. Multi-route backup URLs (`线路2` / `线路3`) across major regional stations and
   deterministic `LiveHubPage` same-station auto-failover.
3. Public HTTP(S) SSRF safety (`PublicHTTPURLError`, `validate_public_http_url`,
   `resolve_public_addresses`) across catalogs, TVBox `.txt` multi-backup parser,
   and EPG feed transport.
4. EPG XMLTV/GZ guide inventories, `EPG_FALLBACK_MIRRORS` automatic mirror
   failover on empty/dead primary feed, and multi-line alias schedule matching.
"""
from __future__ import annotations

from datetime import datetime, timezone
import gzip
import socket
import time
from types import SimpleNamespace

import pytest

from cozone.core import live_catalog, live_epg
from cozone.core.live_catalog import (
    FEATURED_LIVE_CHANNELS,
    GLOBAL_PUBLIC_SOURCES,
    JAPAN_OFFICIAL_CHANNELS,
    MACAU_OFFICIAL_CHANNELS,
    MAINLAND_VERIFIED_CHANNELS,
    RADIO_COMPANION_CHANNELS,
    REGIONAL_VERIFIED_CHANNELS,
    STANDARD_LIVE_CATEGORIES,
    LiveChannel,
    LiveSource,
    PublicHTTPURLError,
    load_source,
    normalize_live_category,
    normalize_region_name,
    parse_playlist_auto,
    parse_txt_playlist,
    validate_public_http_url,
)
from cozone.core.live_epg import (
    DEFAULT_EPG_GUIDES,
    EPG_FALLBACK_MIRRORS,
    REGIONAL_EPG_GUIDES,
    LiveEpgService,
    epg_urls_for_region,
    parse_xmltv_bytes,
)
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore
from tests.qt_helpers import qapp as _shared_qapp


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


@pytest.fixture(autouse=True)
def _zero_public_network_guard(monkeypatch):
    """Block any external DNS or TCP connection in pytest while supporting offline example fixtures."""
    real_create_connection = socket.create_connection

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        clean_host = str(host or "").strip("[]").rstrip(".").lower()
        if clean_host in {"127.0.0.1", "::1", "localhost"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", int(port or 80)))]
        if clean_host in {"example.com", "www.example.com", "media.example.com", "epg.example.com"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", int(port or 80)))]
        raise OSError(f"offline test guard blocked DNS lookup for {host!r}")

    def guarded_create_connection(address, *args, **kwargs):
        host = str(address[0] if isinstance(address, tuple) else address).strip("[]").lower()
        if host in {"127.0.0.1", "::1", "localhost"}:
            return real_create_connection(address, *args, **kwargs)
        raise OSError(f"offline test guard blocked network connection to {address!r}")

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)


_PURGED_DEAD_PATTERNS: tuple[str, ...] = (
    "raw.githubusercontent.com/ChiSheng9/iptv",
    "125.227.210.55",
    "jmp2.uk/plu-",
    "xykt-fix.github.io/Y77.m3u8",
    "live.wcetv.com/hls/master-ttvnews.m3u8",
    "nhkworld.webcdn.stream.ne.jp",
    "stream.live.vc.bbcmedia.co.uk/bbc_world_service",
    "stream.nightride.fm/chillsynth.mp3",
    "120.76.248.139/live/bfgd/",
    "restream.pdtvhd.com/memfs/",
    "iptv-org.github.io/iptv/countries/gb.m3u",
    "epg.pw/xmltv/epg_KR.xml.gz",
    "youtube.com/@CtiNews/live",
    "youtube.com/@setnews/live",
    "youtube.com/@tvtokyo_biz/live",
    "youtube.com/@ytvnews/live",
    "youtube.com/@501Awani/live",
    "s.mxtv.jp/live/",
)


def _all_builtin_channels() -> list[tuple[str, LiveChannel]]:
    items: list[tuple[str, LiveChannel]] = []
    for ch in MAINLAND_VERIFIED_CHANNELS:
        items.append(("mainland", ch))
    for reg, chs in REGIONAL_VERIFIED_CHANNELS.items():
        for ch in chs:
            items.append((f"regional:{reg}", ch))
    for ch in FEATURED_LIVE_CHANNELS:
        items.append(("featured", ch))
    for ch in RADIO_COMPANION_CHANNELS:
        items.append(("radio", ch))
    for ch in MACAU_OFFICIAL_CHANNELS:
        items.append(("macau_official", ch))
    for ch in JAPAN_OFFICIAL_CHANNELS:
        items.append(("japan_official", ch))
    return items


# ---------------------------------------------------------------------------
# 1. Regional Channel Inventories, Purged Dead URLs & Category/Default Contracts
# ---------------------------------------------------------------------------


def test_regional_channel_inventories_and_dead_url_purge() -> None:
    expected_min_counts = {
        "jp": 25,
        "tw": 22,
        "hk": 22,
        "mo": 4,
        "kr": 30,
        "sg": 10,
        "my": 8,
        "us": 28,
        "gb": 26,
        "eu": 28,
        "ca_au": 20,
        "news": 8,
        "documentary": 8,
        "music": 8,
    }
    for region, min_count in expected_min_counts.items():
        pool = REGIONAL_VERIFIED_CHANNELS.get(region, ())
        assert len(pool) >= min_count, f"REGIONAL_VERIFIED_CHANNELS[{region!r}] has {len(pool)} < {min_count}"

    assert len(MAINLAND_VERIFIED_CHANNELS) >= 50
    assert len(FEATURED_LIVE_CHANNELS) >= 60
    assert len(RADIO_COMPANION_CHANNELS) >= 16
    assert len(JAPAN_OFFICIAL_CHANNELS) == 4
    assert len(MACAU_OFFICIAL_CHANNELS) >= 3

    all_entries = _all_builtin_channels()
    seen_keys: set[str] = set()
    for pool_name, ch in all_entries:
        assert ch.key and ch.key not in seen_keys, f"Duplicate channel key {ch.key!r} in {pool_name}"
        seen_keys.add(ch.key)
        assert validate_public_http_url(ch.url, resolve_dns=False) == ch.url
        if ch.logo:
            assert validate_public_http_url(ch.logo, resolve_dns=False) == ch.logo
        if ch.referrer:
            assert validate_public_http_url(ch.referrer, resolve_dns=False) == ch.referrer
        assert ch.country not in {"中国台湾", "中国香港", "中国澳门"}, f"Unnormalized country on {ch.key}"
        for dead_pat in _PURGED_DEAD_PATTERNS:
            assert dead_pat not in ch.url, f"Dead URL pattern {dead_pat!r} remained in {ch.key}: {ch.url}"

    # Verify all GLOBAL_PUBLIC_SOURCES playlist URLs are public HTTPS and free of dead mirrors
    source_keys = {s.key for s in GLOBAL_PUBLIC_SOURCES}
    assert {
        "featured", "tw", "hk", "mo", "cn", "zho", "jp", "kr",
        "sg", "sea", "us", "gb", "eu", "ca_au", "news", "sports",
        "documentary", "music", "radio", "world-all",
    } <= source_keys

    for src in GLOBAL_PUBLIC_SOURCES:
        assert validate_public_http_url(src.playlist_url, resolve_dns=False) == src.playlist_url
        assert src.urls
        for u in src.urls:
            assert validate_public_http_url(u, resolve_dns=False) == u
            for dead_pat in _PURGED_DEAD_PATTERNS:
                assert dead_pat not in u, f"Dead playlist mirror {dead_pat!r} in source {src.key}: {u}"


def test_standard_categories_region_normalization_and_default_jp(qapp, tmp_path, monkeypatch) -> None:
    from cozone.gui.studio.page_live import DEFAULT_LIVE_SOURCE_KEY, LiveHubPage

    assert DEFAULT_LIVE_SOURCE_KEY == "jp"
    assert STANDARD_LIVE_CATEGORIES == (
        "新闻资讯",
        "综合频道",
        "影视剧场",
        "综艺娱乐",
        "体育赛事",
        "动漫少儿",
        "纪录科教",
        "财经商业",
        "音乐生活",
        "广播电台",
        "购物其他",
    )
    assert normalize_live_category("News") == "新闻资讯"
    assert normalize_live_category("Documentary") == "纪录科教"
    assert normalize_live_category("Music") == "音乐生活"
    assert normalize_live_category("Radio") == "广播电台"
    assert normalize_region_name("uk") == "英国"
    assert normalize_region_name("gb") == "英国"
    assert normalize_region_name("中国台湾") == "台湾"
    assert normalize_region_name("中国香港") == "香港"
    assert normalize_region_name("中国澳门") == "澳门"
    assert normalize_region_name("cn") == "中国大陆"

    # Offline load_source seed fallback works for regional + uk alias + documentary + music
    monkeypatch.setattr(live_catalog, "fetch_document", lambda *_a, **_k: (_ for _ in ()).throw(OSError("offline")))
    for skey, def_country in (("jp", "日本"), ("tw", "台湾"), ("hk", "香港"), ("uk", "英国"), ("documentary", "国际"), ("music", "国际")):
        loaded = load_source(
            LiveSource(skey, skey, "测试", "测试目录", "https://example.com/list.m3u", default_country=def_country)
        )
        assert len(loaded) >= 8, f"Expected >= 8 offline verified seed channels for {skey!r}"

    host = SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: "", out_dir=str(tmp_path), live_proxy_enabled=False))
    store = LiveHealthStore(tmp_path / "health.json")
    epg = LiveEpgService(cache_path=tmp_path / "epg.json", logo_dir=tmp_path / "logos")
    page = LiveHubPage(host, health_store=store, auto_probe=False, epg_service=epg)
    try:
        assert page.source_region_combo.currentData() == "jp"
    finally:
        page.shutdown()
        page.close()
        epg.shutdown()


# ---------------------------------------------------------------------------
# 2. Multi-Route Backup URLs & Same-Station Auto-Failover
# ---------------------------------------------------------------------------


def test_multi_route_backup_groups_and_live_hub_failover(qapp, tmp_path) -> None:
    from cozone.gui.studio.page_live import LiveHubPage

    # Collect all direct HLS/stream channels across the catalog
    direct_channels: list[LiveChannel] = []
    seen_urls: set[str] = set()
    for _pool, ch in _all_builtin_channels():
        if ch.source_type in {"hls", "stream"} and ch.url not in seen_urls:
            seen_urls.add(ch.url)
            direct_channels.append(ch)

    group_urls: dict[tuple[str, str], set[str]] = {}
    for ch in direct_channels:
        grp = LiveHubPage._channel_group(ch)
        group_urls.setdefault(grp, set()).add(ch.url)

    # Every major region + news/docu/music/radio must have verified multi-route (>=2 URLs) stations
    required_multi_route_stations = [
        ("nhkworld-japan", "日本"),
        ("nhk综合jojg", "日本"),
        ("shopchannel日本", "日本"),
        ("民视新闻台", "台湾"),
        ("台视新闻台", "台湾"),
        ("tvbs-asia", "台湾"),
        ("东森超视", "台湾"),
        ("人间卫视", "台湾"),
        ("大爱电视", "台湾"),
        ("翡翠台", "香港"),
        ("明珠台", "香港"),
        ("无线新闻", "香港"),
        ("viutv", "香港"),
        ("港台电视32", "香港"),
        ("凤凰中文", "香港"),
        ("凤凰资讯", "香港"),
        ("凤凰香港", "香港"),
        ("澳视澳门", "澳门"),
        ("cctv-1综合", "中国大陆"),
        ("cctv-8电视剧", "中国大陆"),
        ("cctv-9纪录", "中国大陆"),
        ("cctv-13新闻", "中国大陆"),
        ("浙江卫视", "中国大陆"),
        ("广东卫视", "中国大陆"),
        ("河北卫视", "中国大陆"),
        ("安徽卫视", "中国大陆"),
        ("海南卫视", "中国大陆"),
        ("arirangtv", "韩国"),
        ("ebs1tv", "韩国"),
        ("cna亚洲新闻台", "新加坡"),
        ("pbskids", "美国"),
        ("bbcnews", "英国"),
        ("skynews", "英国"),
        ("trtworld", "英国"),
        ("kika", "德国"),
        ("hr-fernsehen", "德国"),
        ("ndrfernsehen", "德国"),
        ("cnninternational", "国际"),
        ("euronews欧洲新闻", "国际"),
        ("aljazeera阿拉伯语", "国际"),
        ("animalplanet", "国际"),
        ("historychannel", "国际"),
        ("deluxemusic", "德国"),
        ("bridgemusic", "国际"),
        ("bbcworldservice", "英国"),
        ("radioswissclassic", "国际"),
        ("somafmgroovesalad", "美国"),
        ("somafmdronezone", "美国"),
    ]
    for station_norm, country_norm in required_multi_route_stations:
        # Match either exact group or prefix when primary has a parenthetical descriptor
        matched_urls: set[str] = set()
        for (g_name, g_country), urls in group_urls.items():
            if g_country == country_norm and (g_name == station_norm or g_name.startswith(station_norm)):
                matched_urls |= urls
        assert len(matched_urls) >= 2, (
            f"Expected >= 2 multi-route backup URLs for ({station_norm!r}, {country_norm!r}), got {len(matched_urls)}"
        )

    # Verify LiveHubPage._on_playback_failed switches directly to same-station 线路2 -> 线路3 on failure
    host = SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: ""))
    store = LiveHealthStore(tmp_path / "failover-health.json")
    epg = LiveEpgService(cache_path=tmp_path / "failover-epg.json", logo_dir=tmp_path / "logos")
    uk_channels = [ch for ch in REGIONAL_VERIFIED_CHANNELS["gb"] if ch.name.startswith("BBC News")][:3]
    assert len(uk_channels) == 3
    now = time.time()
    for ch in uk_channels:
        store.update(
            LiveHealth(
                key=ch.key,
                status=LiveHealthStatus.VERIFIED,
                latency_ms=60,
                checked_at=now,
                expires_at=now + 1800,
            )
        )

    page = LiveHubPage(host, health_store=store, auto_probe=False, epg_service=epg)
    try:
        hopped: list[str] = []
        page.set_channels(tuple(uk_channels))
        page.auto_failover_check.setChecked(True)

        def fake_play(ch, *, reset_auto=True):
            hopped.append(ch.key)
            page._current_channel = ch
            page._active_play_token = 1

        page._play_channel = fake_play  # type: ignore[method-assign]
        page._is_current_playback = lambda: True  # type: ignore[method-assign]
        page._current_channel = uk_channels[0]
        page._auto_switch_hops = 0
        page._tried_keys_in_chain = {uk_channels[0].key}

        page._on_playback_failed("HTTP 502")
        page._on_playback_failed("HTTP 502")
        assert hopped == [uk_channels[1].key, uk_channels[2].key]
    finally:
        page.shutdown()
        page.close()
        epg.shutdown()


# ---------------------------------------------------------------------------
# 3. SSRF Safety & TVBox Multi-Route Parser Contracts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://127.0.0.1:8080/live.m3u8",
        "http://localhost/live.m3u8",
        "http://10.10.1.5/live.m3u8",
        "http://172.20.0.1/live.m3u8",
        "http://192.168.1.100/live.m3u8",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.1.1/live.m3u8",
        "http://[::1]/live.m3u8",
        "http://[::ffff:127.0.0.1]/live.m3u8",
        "http://[64:ff9b::7f00:1]/live.m3u8",
        "http://router.local/live.m3u8",
        "http://internal.lan/live.m3u8",
        "file:///etc/passwd",
        "ftp://93.184.216.34/live.m3u8",
        "https://admin:secret@example.com/live.m3u8",
    ],
)
def test_ssrf_guard_rejects_non_public_targets_across_catalog_and_epg(unsafe_url: str, tmp_path) -> None:
    with pytest.raises(PublicHTTPURLError):
        validate_public_http_url(unsafe_url, resolve_dns=False)

    svc = LiveEpgService(cache_path=tmp_path / "ssrf-epg.json", logo_dir=tmp_path / "logos")
    try:
        with pytest.raises(PublicHTTPURLError):
            svc._fetch_feed_bytes(unsafe_url)
        assert epg_urls_for_region("custom_bad", unsafe_url) == ()
    finally:
        svc.shutdown()


def test_tvbox_txt_multi_backup_parser_preserves_secondary_lines_and_blocks_ssrf() -> None:
    txt_body = "\n".join(
        [
            "日本精选,#genre#",
            "NHK综合,https://example.com/nhk_main.m3u8#https://example.com/nhk_bak2.m3u8$备用高清#http://127.0.0.1/ssrf.m3u8",
            "内网测试,http://192.168.0.1/stream.m3u8",
        ]
    )
    parsed = parse_txt_playlist(txt_body, provider="本地TXT", default_country="jp")
    assert len(parsed) == 2
    assert parsed[0].name == "NHK综合"
    assert parsed[0].country == "日本"
    assert parsed[0].url == "https://example.com/nhk_main.m3u8"
    assert parsed[1].name == "NHK综合 备用高清"
    assert parsed[1].url == "https://example.com/nhk_bak2.m3u8"
    assert parse_playlist_auto(txt_body, provider="本地TXT", default_country="jp") == parsed


# ---------------------------------------------------------------------------
# 4. EPG XMLTV/GZ Inventories, Multi-Mirror Failover & Schedule Matching
# ---------------------------------------------------------------------------


def test_epg_guides_mirror_failover_and_multiline_matching(tmp_path, monkeypatch) -> None:
    default_dict = dict(DEFAULT_EPG_GUIDES)
    assert {"global", "tw", "hk", "sg", "jp"} <= set(default_dict)
    assert {"cn", "kr", "mo", "my", "gb", "uk", "us", "eu", "ca_au"} <= set(REGIONAL_EPG_GUIDES)
    assert REGIONAL_EPG_GUIDES["kr"] == "https://www.open-epg.com/files/korea1.xml.gz"

    for _k, url in (*DEFAULT_EPG_GUIDES, *REGIONAL_EPG_GUIDES.items()):
        assert validate_public_http_url(url, resolve_dns=False) == url
        for dead_pat in _PURGED_DEAD_PATTERNS:
            assert dead_pat not in url

    for region_key, mirrors in EPG_FALLBACK_MIRRORS.items():
        urls = epg_urls_for_region(region_key)
        assert len(urls) >= len(mirrors)
        for u in urls:
            assert validate_public_http_url(u, resolve_dns=False) == u

    # Test automatic EPG mirror failover when primary feed returns empty XML or fails
    now_dt = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    valid_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<tv>"
        '<channel id="BBCNews.uk"><display-name>BBC News</display-name></channel>'
        '<channel id="tw.daai"><display-name>大愛電視</display-name></channel>'
        '<channel id="hk.tvbnews"><display-name>無綫新聞台</display-name></channel>'
        '<channel id="kr.ebs1"><display-name>EBS 1TV</display-name></channel>'
        '<programme start="20261203113000 +0000" stop="20261203123000 +0000" channel="BBCNews.uk">'
        "<title>BBC World News Today</title></programme>"
        '<programme start="20261203113000 +0000" stop="20261203123000 +0000" channel="tw.daai">'
        "<title>大愛全球新聞</title></programme>"
        '<programme start="20261203113000 +0000" stop="20261203123000 +0000" channel="hk.tvbnews">'
        "<title>午間新聞</title></programme>"
        '<programme start="20261203113000 +0000" stop="20261203123000 +0000" channel="kr.ebs1">'
        "<title>EBS Evening Documentary</title></programme>"
        "</tv>"
    ).encode("utf-8")
    gz_payload = gzip.compress(valid_xml)
    empty_gz = gzip.compress(b'<?xml version="1.0" encoding="UTF-8"?><tv></tv>')

    chans, progs = parse_xmltv_bytes(gz_payload, now_ts=now_ts)
    assert len(chans) == 4 and len(progs) == 4

    primary_gb = REGIONAL_EPG_GUIDES["gb"]
    secondary_gb = EPG_FALLBACK_MIRRORS["gb"][1]
    fetched_urls: list[str] = []

    svc = LiveEpgService(
        cache_path=tmp_path / "epg-mirror.json",
        logo_dir=tmp_path / "logos",
        guides=(("gb", primary_gb),),
    )
    try:
        def fake_fetch(url: str, **_kwargs) -> bytes:
            fetched_urls.append(url)
            if url == primary_gb:
                return empty_gz  # Simulate dead/empty primary XMLTV feed
            if url == secondary_gb:
                return gz_payload
            return b""

        monkeypatch.setattr(svc, "_fetch_feed_bytes", fake_fetch)
        monkeypatch.setattr(live_epg.time, "time", lambda: now_ts)
        counts = svc.refresh_feeds_sync(force=True)
        assert fetched_urls == [primary_gb, secondary_gb]
        assert counts["gb"] == 4

        # Multi-route backup channels (`线路2`) match the ingested XMLTV schedules cleanly
        bbc_backup = next(ch for ch in REGIONAL_VERIFIED_CHANNELS["gb"] if ch.name == "BBC News 线路2")
        daai_backup = next(ch for ch in REGIONAL_VERIFIED_CHANNELS["tw"] if ch.name == "大爱电视 线路2")
        tvbnews_backup = next(ch for ch in REGIONAL_VERIFIED_CHANNELS["hk"] if ch.name == "无线新闻 线路2")
        ebs1_backup = next(ch for ch in REGIONAL_VERIFIED_CHANNELS["kr"] if ch.name == "EBS 1TV 线路2")

        assert svc.get_snapshot(bbc_backup, now_ts=now_ts).now_text == "BBC World News Today"
        assert svc.get_snapshot(daai_backup, now_ts=now_ts).now_text == "大愛全球新聞"
        assert svc.get_snapshot(tvbnews_backup, now_ts=now_ts).now_text == "午間新聞"
        assert svc.get_snapshot(ebs1_backup, now_ts=now_ts).now_text == "EBS Evening Documentary"
    finally:
        svc.shutdown()

"""COZONE Studio v1.1.0 S12 regression suite:
- Live catalog expansion to 260+ verified streams (+140 new iptv-org HLS/FLAC streams across 4K, news/finance,
  HK/MO/TW, JP/KR, NASA/nature/science, 24h classic movies, and live concert/music channels) + iptv-org sources.
- Public HTTP(S) SSRF & protocol guard across all built-in streams, logos, referrers, sources, and EPG mirrors.
- Multi-line logical channel normalization & dynamic lowest-latency failover ordering (`ordered_backup_urls_for_channel`),
  demoting dead links (`FAILED` / `RESTRICTED` / `AUTH_REQUIRED`) to the end automatically.
- Multi-mirror concurrent first-win XMLTV EPG racing (`< 1.0s` cold sync, slow-mirror cancellation), gzip byte-limit
  guardrails, and exact `_BUILTIN_EPG_ALIASES` matching for newly added channels.
- Bounded HTTP probe connection pool (`live_probe.py`), atomic LF persistence (`live_health.py`), and UTF-8 LF hygiene.
"""
from __future__ import annotations

from datetime import datetime, timezone
import gzip
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from cozone.core import live_catalog, live_epg, live_probe
from cozone.core.live_catalog import (
    FEATURED_LIVE_CHANNELS,
    GLOBAL_PUBLIC_SOURCES,
    MAINLAND_VERIFIED_CHANNELS,
    RADIO_COMPANION_CHANNELS,
    REGIONAL_VERIFIED_CHANNELS,
    LiveChannel,
    PublicHTTPURLError,
    all_builtin_live_channels,
    load_source,
    logical_channel_group_key,
    normalize_logical_channel_name,
    ordered_backup_channels_for_channel,
    ordered_backup_urls_for_channel,
    validate_public_http_url,
)
from cozone.core.live_epg import (
    DEFAULT_EPG_GUIDES,
    EPG_FALLBACK_MIRRORS,
    MAX_EPG_COMPRESSED_BYTES,
    REGIONAL_EPG_GUIDES,
    VERIFIED_EPG_MIRROR_POOL,
    EpgDecompressionError,
    EpgSecurityError,
    LiveEpgService,
    _BUILTIN_EPG_ALIASES,
    _gunzip_bounded,
    epg_urls_for_region,
    normalize_epg_name,
)
from cozone.core.live_health import LiveHealthStatus, LiveHealthStore
from cozone.core.live_probe import (
    MAX_CACHED_PROBE_SESSIONS,
    PROBE_POOL_CONNECTIONS,
    PROBE_POOL_MAXSIZE,
    close_probe_sessions,
    probe_channels,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _offline_network_fence(monkeypatch: pytest.MonkeyPatch):
    """Guarantee S12 unit tests run 100% offline with zero external DNS or socket egress."""
    real_create_connection = socket.create_connection

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        clean_host = str(host or "").strip("[]").rstrip(".").lower()
        if clean_host in {"127.0.0.1", "::1", "localhost"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", int(port or 80)))]
        if clean_host.endswith(".example.com") or clean_host == "example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", int(port or 80)))]
        raise OSError(f"offline test fence blocked DNS resolution for {host!r}")

    def guarded_create_connection(address, *args, **kwargs):
        host = str(address[0] if isinstance(address, tuple) else address).strip("[]").lower()
        if host in {"127.0.0.1", "::1", "localhost"}:
            return real_create_connection(address, *args, **kwargs)
        raise OSError(f"offline test fence blocked TCP connection to {address!r}")

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)


def _fmt_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def _xmltv_fixture(now_ts: float, items: list[tuple[str, str, str]]) -> bytes:
    st = _fmt_utc(now_ts - 900)
    en = _fmt_utc(now_ts + 1800)
    nx_en = _fmt_utc(now_ts + 3600)
    parts = ['<?xml version="1.0" encoding="UTF-8"?><tv>']
    for cid, display_name, show_title in items:
        parts.append(f'<channel id="{cid}"><display-name>{display_name}</display-name></channel>')
        parts.append(
            f'<programme start="{st}" stop="{en}" channel="{cid}"><title>{show_title}</title></programme>'
        )
        parts.append(
            f'<programme start="{en}" stop="{nx_en}" channel="{cid}"><title>{show_title} Next</title></programme>'
        )
    parts.append("</tv>")
    return "".join(parts).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Built-in Catalog Scale (>= 260+, +85 new streams), Categories & SSRF Hygiene
# ---------------------------------------------------------------------------


def test_builtin_catalog_exceeds_260_verified_streams_and_preserves_all_categories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    all_entries = all_builtin_live_channels(include_official_web=True, deduplicate_urls=False)
    direct_unique = all_builtin_live_channels(include_official_web=False, deduplicate_urls=True)
    hls_unique = [ch for ch in direct_unique if ch.source_type == "hls" or ".m3u8" in ch.url.lower()]
    logical_groups = {logical_channel_group_key(ch) for ch in direct_unique}
    s12_added = [ch for ch in all_entries if "-s12-" in ch.key]

    assert len(all_entries) >= 260
    assert len(direct_unique) >= 260
    assert len(hls_unique) >= 260
    assert len(logical_groups) >= 260
    assert len(s12_added) >= 85, f"Expected >= 85 net-new S12 verified streams, got {len(s12_added)}"

    # Core existing regional & thematic pools remain intact and expanded
    assert len(MAINLAND_VERIFIED_CHANNELS) >= 75
    assert len(FEATURED_LIVE_CHANNELS) >= 62
    assert len(RADIO_COMPANION_CHANNELS) >= 22
    assert not hasattr(live_catalog, "MACAU_OFFICIAL_CHANNELS")
    assert not hasattr(live_catalog, "JAPAN_OFFICIAL_CHANNELS")
    assert all(ch.source_type in {"hls", "stream", "youtube_live"} for ch in all_entries)
    for reg_key in ("tw", "hk", "mo", "jp", "kr", "sg", "my", "us", "gb", "eu", "ca_au", "news", "documentary", "movies", "music"):
        assert len(REGIONAL_VERIFIED_CHANNELS.get(reg_key, ())) >= 4, f"Missing regional pool {reg_key}"

    # Verify required flagship themes exist in built-in direct streams:
    # 4K/UHD, NHK World, DW, France 24, CNA, Bloomberg, Al Jazeera, Reuters, NASA/space, 24h movies, concerts/FLAC
    names_blob = " | ".join(f"{ch.name} {ch.notes}" for ch in direct_unique).lower()
    for required_brand in (
        "4k",
        "nhk world",
        "dw",
        "france 24",
        "cna",
        "bloomberg",
        "al jazeera",
        "reuters",
        "nasa",
        "love nature",
        "bbc earth",
        "national geographic",
        "classic movies",
        "qello concerts",
        "stingray classica",
        "flac",
    ):
        assert required_brand in names_blob, f"Missing required verified channel brand/theme: {required_brand!r}"

    # Verify iptv-org subscription sources are registered in GLOBAL_PUBLIC_SOURCES and load offline seeds
    src_by_key = {src.key: src for src in GLOBAL_PUBLIC_SOURCES}
    for key in ("movies", "science", "business", "documentary", "news", "music", "tw", "hk", "jp", "zho", "world-all"):
        assert key in src_by_key, f"Missing iptv-org source {key!r} in GLOBAL_PUBLIC_SOURCES"
        assert any("iptv-org.github.io/iptv/" in u for u in src_by_key[key].urls)

    monkeypatch.setattr(live_catalog, "fetch_document", lambda *_a, **_k: (_ for _ in ()).throw(OSError("offline")))
    for new_src_key in ("movies", "science", "business"):
        seeded = load_source(src_by_key[new_src_key])
        assert len(seeded) >= 8, f"Expected >= 8 offline seed channels for {new_src_key!r}"


def test_all_builtin_urls_sources_and_epg_mirrors_pass_strict_public_http_validation() -> None:
    all_entries = all_builtin_live_channels(include_official_web=True, deduplicate_urls=False)
    seen_keys: set[str] = set()

    for ch in all_entries:
        assert ch.key and ch.key not in seen_keys, f"Duplicate channel key: {ch.key}"
        seen_keys.add(ch.key)
        assert validate_public_http_url(ch.url, resolve_dns=False) == ch.url
        if ch.logo:
            assert validate_public_http_url(ch.logo, resolve_dns=False) == ch.logo
        if ch.referrer:
            assert validate_public_http_url(ch.referrer, resolve_dns=False) == ch.referrer

    for src in GLOBAL_PUBLIC_SOURCES:
        assert src.playlist_url.startswith("https://")
        assert validate_public_http_url(src.playlist_url, resolve_dns=False) == src.playlist_url
        for u in src.urls:
            assert validate_public_http_url(u, resolve_dns=False) == u

    for mirror_url in VERIFIED_EPG_MIRROR_POOL:
        assert validate_public_http_url(mirror_url, resolve_dns=False) == mirror_url

    # Reject private/loopback/link-local/illegal protocol URLs deterministically
    for illegal in (
        "rtmp://93.184.216.34/live/stream",
        "rtsp://93.184.216.34/live/stream",
        "udp://@239.1.1.1:5000",
        "mms://93.184.216.34/live",
        "file:///C:/Windows/win.ini",
        "http://127.0.0.1:8080/live.m3u8",
        "http://10.0.0.5/live.m3u8",
        "http://172.16.12.1/live.m3u8",
        "http://192.168.1.20/live.m3u8",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/live.m3u8",
        "http://[fe80::1]/live.m3u8",
        "http://box.local/live.m3u8",
        "https://user:pass@example.com/live.m3u8",
    ):
        with pytest.raises(PublicHTTPURLError):
            validate_public_http_url(illegal, resolve_dns=False)


# ---------------------------------------------------------------------------
# 2. Multi-Line Channel Normalization & Dynamic Latency-Based Failover Ordering
# ---------------------------------------------------------------------------


def test_logical_channel_normalization_groups_backups_without_merging_distinct_languages() -> None:
    assert normalize_logical_channel_name("NHK WORLD-JAPAN") == normalize_logical_channel_name("NHK WORLD-JAPAN 线路5")
    assert normalize_logical_channel_name("TVB翡翠台 1080P", "香港") == normalize_logical_channel_name("翡翠台 线路2", "香港")
    assert normalize_logical_channel_name("無綫新聞台", "香港") == normalize_logical_channel_name("无线新闻 线路2", "香港")
    assert normalize_logical_channel_name("鳳凰衛視中文台", "香港") == normalize_logical_channel_name("凤凰中文 线路2", "香港")
    assert normalize_logical_channel_name("CCTV-4 中文国际") == normalize_logical_channel_name("CCTV-4 中文国际 线路3")
    assert normalize_logical_channel_name("DW 德国之声") == normalize_logical_channel_name("DW English (1080p)")
    assert normalize_logical_channel_name("BBC Earth (1080p)") == normalize_logical_channel_name("BBC Earth 线路2")

    # Distinct language editions & CCTV-5 vs CCTV-5+ must NEVER collide
    assert normalize_logical_channel_name("CCTV-5 体育") != normalize_logical_channel_name("CCTV-5+ 体育赛事")
    assert normalize_logical_channel_name("CGTN 英语 1080P") != normalize_logical_channel_name("CGTN 法语 1080P")
    assert normalize_logical_channel_name("DW 德国之声") != normalize_logical_channel_name("DW 德国之声 西语 1080P")

    # Built-in multi-line channels aggregate >= 3 distinct URLs automatically
    nhk_primary = next(ch for ch in FEATURED_LIVE_CHANNELS if ch.key == "feat-jp-nhkworld")
    nhk_urls = ordered_backup_urls_for_channel(nhk_primary)
    assert len(nhk_urls) >= 5
    assert nhk_urls[0] == nhk_primary.url
    assert len(set(nhk_urls)) == len(nhk_urls)


def test_ordered_backup_urls_for_channel_sorts_by_lowest_latency_and_demotes_dead_links(tmp_path: Path) -> None:
    now = 1_850_000_000.0
    store = LiveHealthStore(tmp_path / "failover-order.json")

    lines = [
        LiveChannel(
            key="line-dead-primary",
            name="NHK WORLD-JAPAN",
            provider="精选",
            country="日本",
            language="英语",
            category="新闻资讯",
            url="https://cdn1.example.com/nhk_primary.m3u8",
            source_type="hls",
        ),
        LiveChannel(
            key="line-slow-ok",
            name="NHK WORLD-JAPAN 线路2",
            provider="精选",
            country="日本",
            language="英语",
            category="新闻资讯",
            url="https://cdn2.example.com/nhk_slow.m3u8",
            source_type="hls",
        ),
        LiveChannel(
            key="line-unprobed",
            name="NHK WORLD-JAPAN 线路3",
            provider="精选",
            country="日本",
            language="英语",
            category="新闻资讯",
            url="https://cdn3.example.com/nhk_unprobed.m3u8",
            source_type="hls",
        ),
        LiveChannel(
            key="line-fast-ok",
            name="NHK WORLD-JAPAN 线路4",
            provider="精选",
            country="日本",
            language="英语",
            category="新闻资讯",
            url="https://cdn4.example.com/nhk_fast.m3u8",
            source_type="hls",
        ),
        LiveChannel(
            key="line-restricted",
            name="NHK WORLD-JAPAN 线路5",
            provider="精选",
            country="日本",
            language="英语",
            category="新闻资讯",
            url="https://cdn5.example.com/nhk_geo.m3u8",
            source_type="hls",
        ),
        LiveChannel(
            key="other-station",
            name="日テレNEWS24",
            provider="精选",
            country="日本",
            language="日语",
            category="新闻资讯",
            url="https://cdn6.example.com/ntv24.m3u8",
            source_type="hls",
        ),
    ]

    # Without health_store: preserves catalog order starting with primary, excluding other stations
    unranked = ordered_backup_urls_for_channel(lines[0], catalog=lines)
    assert unranked == (
        "https://cdn1.example.com/nhk_primary.m3u8",
        "https://cdn2.example.com/nhk_slow.m3u8",
        "https://cdn3.example.com/nhk_unprobed.m3u8",
        "https://cdn4.example.com/nhk_fast.m3u8",
        "https://cdn5.example.com/nhk_geo.m3u8",
    )

    # Record health: primary failed (even with 15ms fast RST!), line 2 is 420ms, line 4 is 78ms, line 5 restricted
    store.record_probe("line-dead-primary", status=LiveHealthStatus.FAILED, latency_ms=15, tested_at=now, ttl_sec=900)
    store.record_probe("line-slow-ok", status=LiveHealthStatus.VERIFIED, latency_ms=420, tested_at=now, ttl_sec=900)
    store.record_probe("line-fast-ok", status=LiveHealthStatus.REACHABLE, latency_ms=78, tested_at=now, ttl_sec=900)
    store.record_probe("line-restricted", status=LiveHealthStatus.RESTRICTED, latency_ms=30, tested_at=now, ttl_sec=900)

    ranked = ordered_backup_urls_for_channel(lines[0], health_store=store, catalog=lines, now=now)
    assert ranked == (
        "https://cdn4.example.com/nhk_fast.m3u8",      # Healthy 78ms -> #1
        "https://cdn2.example.com/nhk_slow.m3u8",      # Healthy 420ms -> #2
        "https://cdn3.example.com/nhk_unprobed.m3u8",  # Unprobed -> #3
        "https://cdn1.example.com/nhk_primary.m3u8",   # Dead (FAILED) -> demoted to tail
        "https://cdn5.example.com/nhk_geo.m3u8",       # Dead (RESTRICTED) -> demoted to tail
    )

    # Built-in catalog cross-pool lookup: probing CCTV-1 backup faster than primary reorders built-in backups
    cctv1 = next(ch for ch in MAINLAND_VERIFIED_CHANNELS if ch.key == "cn-cctv1-1")
    cctv1_bak = next(ch for ch in MAINLAND_VERIFIED_CHANNELS if ch.key == "cn-cctv1-2")
    store.record_probe(cctv1.key, status=LiveHealthStatus.FAILED, latency_ms=50, tested_at=now, ttl_sec=900)
    store.record_probe(cctv1_bak.key, status=LiveHealthStatus.REACHABLE, latency_ms=110, tested_at=now, ttl_sec=900)
    cctv1_ranked = ordered_backup_urls_for_channel(cctv1, store, now=now)
    assert cctv1_ranked[0] == cctv1_bak.url
    assert cctv1_ranked[-1] == cctv1.url
    assert [ch.url for ch in ordered_backup_channels_for_channel(cctv1, store, now=now)] == list(cctv1_ranked)


# ---------------------------------------------------------------------------
# 3. Multi-Mirror Concurrent XMLTV EPG Racing (< 1.0s), Gzip Caps & Aliases
# ---------------------------------------------------------------------------


def test_epg_mirror_pool_deduplication_and_subsecond_first_win_racing(tmp_path: Path) -> None:
    assert "https://live.fanmingming.cn/e.xml" in VERIFIED_EPG_MIRROR_POOL
    assert "https://epg.112114.xyz/pp.xml.gz" in VERIFIED_EPG_MIRROR_POOL
    assert len(VERIFIED_EPG_MIRROR_POOL) == len(set(VERIFIED_EPG_MIRROR_POOL))

    for reg_key in ("global", "cn", "hk", "mo", "tw"):
        reg_urls = epg_urls_for_region(reg_key)
        assert "https://live.fanmingming.cn/e.xml" in reg_urls
        assert "https://epg.112114.xyz/pp.xml.gz" in reg_urls
        assert len(reg_urls) == len(set(reg_urls))

    for reg_key, mirrors in EPG_FALLBACK_MIRRORS.items():
        assert len(mirrors) == len(set(mirrors)), f"Duplicate mirror URL in EPG_FALLBACK_MIRRORS[{reg_key!r}]"
    assert {"global", "tw", "hk", "sg", "jp"} <= set(dict(DEFAULT_EPG_GUIDES))
    assert {"cn", "kr", "mo", "my", "gb", "uk", "us", "eu", "ca_au"} <= set(REGIONAL_EPG_GUIDES)

    # Race simulation: primary mirror hangs for 4.0s (until cancelled), fast mirror returns in 60ms,
    # third mirror takes 500ms -> cold sync must finish in < 0.6s (< 1.0s) and cancel slow mirrors!
    now_ts = time.time()
    fast_payload = gzip.compress(
        _xmltv_fixture(now_ts, [("CCTV1.cn", "CCTV-1 综合", "新闻联播"), ("ReutersTV.us@SD", "Reuters TV", "Reuters World")])
    )
    slow_cancelled = threading.Event()

    svc = LiveEpgService(
        cache_path=tmp_path / "epg-race.json",
        logo_dir=tmp_path / "logos",
        guides=(
            (
                "cn",
                (
                    "https://slow1.example.com/epg_CN.xml.gz",
                    "https://fast2.example.com/e.xml",
                    "https://medium3.example.com/pp.xml.gz",
                ),
            ),
        ),
    )
    try:
        def fake_race_fetch(url: str, *, cancel_event: threading.Event | None = None, **_kw) -> bytes:
            if "slow1.example.com" in url:
                if cancel_event is not None and cancel_event.wait(timeout=4.0):
                    slow_cancelled.set()
                    return b""
                time.sleep(4.0)
                return b""
            if "fast2.example.com" in url:
                time.sleep(0.06)
                return fast_payload
            time.sleep(0.50)
            return fast_payload

        svc._fetch_feed_bytes = fake_race_fetch  # type: ignore[method-assign]
        t0 = time.monotonic()
        counts = svc.refresh_feeds_sync(force=True)
        elapsed = time.monotonic() - t0

        assert counts["cn"] == 2
        assert elapsed < 0.85, f"Expected multi-mirror race cold sync < 1.0s, took {elapsed:.3f}s"
        assert slow_cancelled.wait(timeout=0.5), "Winning mirror must signal cancel_event to abort slow mirrors"
        diag = svc.feed_diagnostics()["cn"]
        assert diag["state"] == "ok"
        assert diag["succeeded_url"] == "https://fast2.example.com/e.xml"
    finally:
        svc.shutdown()


def test_epg_dtd_primary_recovers_via_mirror_and_gzip_size_caps_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_ts = time.time()
    dtd_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<!DOCTYPE tv SYSTEM "xmltv.dtd">'
        b'<tv><channel id="a"><display-name>A</display-name></channel></tv>'
    )
    clean_gz = gzip.compress(_xmltv_fixture(now_ts, [("NHKWorldJapan.jp@HD", "NHK WORLD-JAPAN", "NHK Newsline")]))

    with pytest.raises(EpgSecurityError):
        live_epg.parse_xmltv_bytes(dtd_xml, now_ts=now_ts)

    # Primary mirror returns forbidden DTD -> race automatically adopts clean secondary mirror
    svc = LiveEpgService(
        cache_path=tmp_path / "epg-dtd-race.json",
        logo_dir=tmp_path / "logos",
        guides=(("global", ("https://dtd.example.com/guide.xml", "https://clean.example.com/epg.xml.gz")),),
    )
    try:
        svc._fetch_feed_bytes = lambda url, **_kw: dtd_xml if "dtd.example.com" in url else clean_gz  # type: ignore[method-assign]
        counts = svc.refresh_feeds_sync(force=True)
        assert counts["global"] == 1
        assert svc.feed_diagnostics()["global"]["succeeded_url"] == "https://clean.example.com/epg.xml.gz"
    finally:
        svc.shutdown()

    # Decompressed XML gzip bomb cap
    bomb = gzip.compress(b"X" * (512 * 1024))
    with pytest.raises(EpgDecompressionError):
        _gunzip_bounded(bomb, max_bytes=64 * 1024)

    # Compressed download stream byte ceiling in _fetch_feed_bytes
    monkeypatch.setattr(live_epg, "MAX_EPG_COMPRESSED_BYTES", 32 * 1024)

    class _OversizedResponse:
        status_code = 200

        @staticmethod
        def iter_content(chunk_size: int = 65536):
            del chunk_size
            for _ in range(4):
                yield b"Z" * 16384

        @staticmethod
        def close() -> None:
            pass

    class _FakePublicSession:
        trust_env = False

        def mount(self, *_a, **_k) -> None:
            pass

        @staticmethod
        def get(*_a, **_k) -> _OversizedResponse:
            return _OversizedResponse()

        @staticmethod
        def close() -> None:
            pass

    import cozone.core.cinema_proxy as cp_mod

    monkeypatch.setattr(cp_mod, "_PublicSession", _FakePublicSession)
    cap_svc = LiveEpgService(cache_path=tmp_path / "epg-cap.json", logo_dir=tmp_path / "logos")
    try:
        with pytest.raises(EpgDecompressionError):
            cap_svc._fetch_feed_bytes("https://epg.example.com/huge.xml.gz")
        assert MAX_EPG_COMPRESSED_BYTES > 0
    finally:
        cap_svc.shutdown()


def test_expanded_builtin_epg_aliases_match_new_international_hkmotw_jp_and_thematic_channels(
    tmp_path: Path,
) -> None:
    now_ts = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    schedule_rows = [
        ("reuterstv.us@sd", "Reuters", "Reuters Global Markets"),
        ("yahoofinance.us@sd", "Yahoo Finance", "Market Domination"),
        ("cnbctv18primehd.in@sd", "CNBC Prime", "Global Closing Bell"),
        ("bloombergtv.us@plus", "Bloomberg TV+", "Bloomberg Surveillance 4K"),
        ("dw.de@english", "DW", "DW News Today"),
        ("france24.fr@arabic", "France 24 Arabic", "Journal France 24"),
        ("euronewsfrench.fr@sd", "Euronews Francais", "Euronews Soir"),
        ("bfmtv.fr@sd", "BFM TV", "Premiere Edition"),
        ("cgtnglobalbiz.cn@sd", "CGTN Global Biz", "Global Business"),
        ("nhkworldjapan.jp@hd", "NHK WORLD", "NHK Newsline Asia"),
        ("tvtokyo.jp@jotxdtv", "テレビ東京", "WBS ワールドビジネスサテライト"),
        ("nippontv.jp@joaxdtv", "日本テレビ", "news zero"),
        ("tvasahi.jp@joexdtv", "テレビ朝日", "報道ステーション"),
        ("fujitv.jp@jocxdtv", "フジテレビ", "Live News α"),
        ("hk.jade.epg", "翡翠台", "東張西望"),
        ("hk.phoenix.hk", "鳳凰衛視香港台", "香港晨報"),
        ("tw.setdrama", "三立戲劇台", "台灣好戲"),
        ("tw.vlmax", "緯來精采台", "精采綜藝"),
        ("mo.tdmsat", "澳視衛星", "澳門新聞"),
        ("kix.hk@sd", "KIX", "Action Prime"),
        ("cn.straits", "海峽衛視", "今日海峽"),
        ("cn.gztv", "廣州電視台綜合", "廣視新聞"),
        ("nasatv.mk@sd", "NASA", "ISS Live Earth Views"),
        ("outersphere.us@sd", "OuterSphere", "Deep Space Missions"),
        ("lovenature.ca@4kczechia", "Love Nature", " Coral Kingdoms 4K"),
        ("bbcearth.uk@us", "BBC Earth", "Planet Earth Live"),
        ("nationalgeographic.mx@sd", "National Geographic", "Cosmos Possible Worlds"),
        ("curiositynow.de@en", "CuriosityStream", "Quantum Universe"),
        ("qelloconcertsbystingray.ca@sd", "Qello Concerts", "Live Symphony Arena"),
        ("stingrayclassica.ca@sd", "Stingray Classica", "Vienna Philharmonic Live"),
        ("stingraydjazz.ca@sd", "Stingray DJAZZ", "Montreux Jazz Festival"),
        ("amcthrillers.us@sd", "AMC Thrillers", "Midnight Suspense"),
        ("bbcdrama.uk@us", "BBC Drama", "Sherlock Special"),
    ]
    xml_bytes = _xmltv_fixture(now_ts, schedule_rows)

    svc = LiveEpgService(cache_path=tmp_path / "epg-aliases.json", logo_dir=tmp_path / "logos")
    try:
        assert svc.ingest_xmltv_bytes(xml_bytes, feed_key="aliases", now_ts=now_ts, strict=True) == len(schedule_rows)

        probe_cases = [
            ("Reuters TV (1080p)", "国际", "Reuters Global Markets"),
            ("Yahoo! Finance (1080p)", "美国", "Market Domination"),
            ("CNBC TV18 Prime HD (1080p)", "国际", "Global Closing Bell"),
            ("Bloomberg TV + 4K (2160p)", "美国", "Bloomberg Surveillance 4K"),
            ("DW 德国之声 线路2", "国际", "DW News Today"),
            ("France 24 阿语 1080P", "法国", "Journal France 24"),
            ("Euronews 法语 (720p)", "法国", "Euronews Soir"),
            ("BFM TV (1080p)", "法国", "Premiere Edition"),
            ("CGTN Global Biz (1080p)", "中国大陆", "Global Business"),
            ("NHK WORLD-JAPAN 线路5", "日本", "NHK Newsline Asia"),
            ("TV Tokyo", "日本", "WBS ワールドビジネスサテライト"),
            ("Nippon TV", "日本", "news zero"),
            ("TV Asahi", "日本", "報道ステーション"),
            ("Fuji TV", "日本", "Live News α"),
            ("TVB翡翠台 1080P", "香港", "東張西望"),
            ("凤凰香港台", "香港", "香港晨報"),
            ("三立戏剧", "台湾", "台灣好戲"),
            ("纬来精采", "台湾", "精采綜藝"),
            ("澳视卫星", "澳门", "澳門新聞"),
            ("KIX (1080p)", "香港", "Action Prime"),
            ("海峡卫视", "中国大陆", "今日海峽"),
            ("广州综合", "中国大陆", "廣視新聞"),
            ("NASA TV (1080p)", "国际", "ISS Live Earth Views"),
            ("OuterSphere 太空探索 (1080p)", "国际", "Deep Space Missions"),
            ("Love Nature 4K", "国际", "Coral Kingdoms 4K"),
            ("BBC Earth 线路2", "国际", "Planet Earth Live"),
            ("National Geographic 线路3", "国际", "Cosmos Possible Worlds"),
            ("Curiosity NOW (1080p)", "国际", "Quantum Universe"),
            ("Qello Concerts by Stingray (1080p)", "国际", "Live Symphony Arena"),
            ("Stingray Classica 古典现场 (1080p)", "国际", "Vienna Philharmonic Live"),
            ("Stingray DJAZZ 爵士现场 (1080p)", "国际", "Montreux Jazz Festival"),
            ("AMC Thrillers (1080p)", "国际", "Midnight Suspense"),
            ("BBC Drama 线路2", "国际", "Sherlock Special"),
        ]
        for ch_name, country, expected_show in probe_cases:
            norm = normalize_epg_name(ch_name)
            assert norm in _BUILTIN_EPG_ALIASES or len(norm) >= 3
            ch = LiveChannel(
                key=f"alias-{norm}",
                name=ch_name,
                provider="S12",
                country=country,
                language="中文",
                category="综合频道",
                url="https://media.example.com/live.m3u8",
                source_type="hls",
            )
            snap = svc.get_snapshot(ch, now_ts=now_ts)
            assert snap.now_text == expected_show, f"Channel {ch_name!r} ({norm!r}) matched {snap.now_text!r} != {expected_show!r}"
    finally:
        svc.shutdown()


# ---------------------------------------------------------------------------
# 4. Bounded Probe Connection Pool, Atomic LF Persistence & File Line-Ending Guard
# ---------------------------------------------------------------------------


def test_bounded_probe_session_pool_and_atomic_lf_health_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    close_probe_sessions()
    try:
        assert PROBE_POOL_CONNECTIONS == 24
        assert PROBE_POOL_MAXSIZE == 24
        assert MAX_CACHED_PROBE_SESSIONS == 4

        s_direct_1 = live_probe._probe_session(None)
        s_direct_2 = live_probe._probe_session("")
        assert s_direct_1 is s_direct_2
        adapter = s_direct_1.get_adapter("https://example.com/")
        assert adapter._pool_connections == PROBE_POOL_CONNECTIONS
        assert adapter._pool_maxsize == PROBE_POOL_MAXSIZE
        assert adapter._pool_block is True

        # Exceed MAX_CACHED_PROBE_SESSIONS -> oldest cached pool is evicted and closed
        for idx in range(MAX_CACHED_PROBE_SESSIONS + 2):
            live_probe._probe_session(f"http://127.0.0.1:{18080 + idx}")
        assert len(live_probe._PROBE_SESSIONS) <= MAX_CACHED_PROBE_SESSIONS
    finally:
        close_probe_sessions()

    # probe_channels(..., health_store=store) persists results atomically with pure LF (0 CRLF, 0 BOM)
    ts_packet = (b"\x47\x41\x01\x10\xff" + b"\x00" * 183) * 2
    monkeypatch.setattr(
        live_probe,
        "fetch_document",
        lambda url, **_kw: SimpleNamespace(status=200, body=ts_packet, content_type="video/mp2t", url=url),
    )
    health_file = tmp_path / "probed-health.json"
    store = LiveHealthStore(health_file)
    batch = [
        LiveChannel(
            key=f"p-{i}",
            name=f"测试频道 {i}",
            provider="S12",
            country="日本",
            language="日语",
            category="新闻资讯",
            url=f"https://node{i}.example.com/live.ts",
            source_type="stream",
        )
        for i in range(4)
    ]
    results = probe_channels(batch, concurrency=4, timeout=2.0, health_store=store)
    assert len(results) == 4
    assert all(store.get(f"p-{i}").status == LiveHealthStatus.REACHABLE for i in range(4))
    assert list(tmp_path.glob("*.tmp")) == []
    raw_health = health_file.read_bytes()
    assert not raw_health.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw_health


def test_s12_whitelist_files_are_pure_utf8_lf_with_zero_crlf_and_zero_bom() -> None:
    targets = [
        ROOT / "cozone" / "core" / "live_catalog.py",
        ROOT / "cozone" / "core" / "live_epg.py",
        ROOT / "cozone" / "core" / "live_health.py",
        ROOT / "cozone" / "core" / "live_probe.py",
        ROOT / "tests" / "test_v110_s12_live_sources_epg.py",
    ]
    for path in targets:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path}"
        raw.decode("utf-8")

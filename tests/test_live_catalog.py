import socket
from types import SimpleNamespace

import pytest

from cozone.core import live_catalog
from cozone.core.live_catalog import LiveCatalogError, LiveChannel, parse_m3u
from cozone.core.media_transport import _payload_mime


@pytest.fixture(autouse=True)
def _example_dns(monkeypatch):
    """Keep existing example.com fixtures offline while exercising real validation."""
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host in {"example.com", "www.example.com"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port or 80))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", fake_getaddrinfo)


def test_m3u_manifests_are_metadata_but_audio_payloads_are_not():
    assert _payload_mime("audio/x-mpegurl") is False
    assert _payload_mime("application/vnd.apple.mpegurl; charset=utf-8") is False
    assert _payload_mime("audio/mpeg") is True


def test_builtin_live_pools_are_100_percent_pure_native():
    assert not hasattr(live_catalog, "JAPAN_OFFICIAL_CHANNELS")
    assert not hasattr(live_catalog, "MACAU_OFFICIAL_CHANNELS")
    channels = live_catalog.all_builtin_live_channels(include_official_web=True, deduplicate_urls=False)
    assert len(channels) >= 260
    assert all(ch.source_type in {"hls", "stream", "youtube_live"} for ch in channels)
    assert all(ch.source_type != "official_web" for ch in channels)


def test_global_directory_contains_bounded_public_playlist_presets():
    sources = live_catalog.GLOBAL_PUBLIC_SOURCES
    assert len(sources) >= 15
    keys = {item.key for item in sources}
    assert len(keys) == len(sources)
    assert {"featured", "tw", "hk", "mo", "cn", "zho", "jp", "kr", "sg", "us", "gb", "world-all"} <= keys
    assert all(item.playlist_url.startswith("https://") for item in sources)
    assert next(item for item in sources if item.key == "jp").default_country == "日本"
    assert next(item for item in sources if item.key == "tw").default_country == "台湾"
    assert next(item for item in sources if item.key == "tw").name == "台湾"
    assert next(item for item in sources if item.key == "hk").default_country == "香港"
    assert next(item for item in sources if item.key == "hk").name == "香港"
    assert next(item for item in sources if item.key == "mo").default_country == "澳门"
    assert next(item for item in sources if item.key == "mo").name == "澳门"
    assert next(item for item in sources if item.key == "cn").name == "中国大陆 · 卫视"
    assert next(item for item in sources if item.key == "cn").default_country == "中国大陆"
    assert len(live_catalog.FEATURED_LIVE_CHANNELS) >= 20


def test_parse_m3u_classifies_youtube_as_youtube_live_filters_web_wrappers_and_cleans_noise_tags():
    text = """#EXTM3U
#EXTINF:-1 group-title="News",CTV News [Geo-blocked] Ⓨ
https://www.youtube.com/watch?v=TCnaIE_SAtM
#EXTINF:-1 group-title="Gaming",Twitch Wrapper
https://www.twitch.tv/somechannel
#EXTINF:-1 group-title="General",RTHK TV 31 (1080p) [Not 24/7]
https://example.com/rthk.m3u8
"""
    channels = parse_m3u(text, provider="测试源", default_country="台湾")
    assert len(channels) == 2
    assert channels[0].source_type == "youtube_live"
    assert channels[0].name == "CTV News"
    assert channels[0].country == "台湾"
    assert channels[1].source_type == "hls"
    assert channels[1].name == "RTHK TV 31 (1080p)"


def test_parse_m3u_reads_metadata_options_and_stream_type():
    text = """#EXTM3U
#EXTINF:-1 tvg-id="News.jp" tvg-name="News JP" tvg-logo="https://example.com/logo.png" tvg-language="ja" group-title="News;Japan",日本新闻
#EXTVLCOPT:http-referrer=https://example.com/watch
#EXTVLCOPT:http-user-agent=COZONE-Test
https://example.com/live/index.m3u8
#EXTINF:-1 group-title="Kids",Kids TV
https://example.com/kids.ts
"""
    channels = parse_m3u(text, provider="测试源", default_country="日本")
    assert [item.name for item in channels] == ["日本新闻", "Kids TV"]
    assert channels[0].source_type == "hls"
    assert channels[0].logo == "https://example.com/logo.png"
    assert channels[0].referrer == "https://example.com/watch"
    assert channels[0].user_agent == "COZONE-Test"
    assert channels[0].country == "日本"
    assert channels[0].category == "News"
    assert channels[1].source_type == "stream"


def test_parse_m3u_rejects_empty_or_non_http_playlists():
    with pytest.raises(LiveCatalogError):
        parse_m3u("#EXTM3U\n", provider="空")
    with pytest.raises(LiveCatalogError):
        parse_m3u("#EXTINF:-1,Bad\nfile:///tmp/local.m3u8", provider="本地")


def test_channel_dict_round_trip_ignores_unknown_fields():
    channel = live_catalog.FEATURED_LIVE_CHANNELS[0]
    restored = LiveChannel.from_dict({**channel.to_dict(), "future": True})
    assert restored == channel


def test_load_m3u_uses_bounded_transport_and_decodes_bom(monkeypatch):
    captured = {}

    def fake_fetch(url, **kwargs):
        captured.update(url=url, **kwargs)
        return SimpleNamespace(status=200, body=b"\xef\xbb\xbf#EXTM3U\n#EXTINF:-1,One\nhttps://example.com/one.m3u8\n")

    monkeypatch.setattr(live_catalog, "fetch_document", fake_fetch)
    channels = live_catalog.load_m3u("https://example.com/list.m3u", provider="示例", timeout=3)
    assert channels[0].name == "One"
    assert captured["url"] == "https://example.com/list.m3u"
    assert captured["max_bytes"] == live_catalog.MAX_PLAYLIST_BYTES
    assert captured["timeout"] == 3


def test_load_m3u_reports_http_and_connection_errors(monkeypatch):
    monkeypatch.setattr(live_catalog, "fetch_document", lambda *args, **kwargs: SimpleNamespace(status=503, body=b""))
    with pytest.raises(LiveCatalogError, match="503"):
        live_catalog.load_m3u("https://example.com/list.m3u", provider="示例")

    def broken(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(live_catalog, "fetch_document", broken)
    with pytest.raises(LiveCatalogError, match="OSError"):
        live_catalog.load_m3u("https://example.com/list.m3u", provider="示例")


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/stream.m3u8",
        "ftp://example.com/stream",
        "http://user:secret@example.com/stream",
        "http://user@example.com/stream",
        "http://example.com:0/stream",
        "http://example.com:70000/stream",
        "http://localhost/stream",
        "http://LOCALHOST./stream",
        "http://service.local/stream",
        "http://example.com\\@127.0.0.1/stream",
        "http://127.0.0.1/stream",
        "http://10.0.0.1/stream",
        "http://172.16.0.1/stream",
        "http://192.168.1.1/stream",
        "http://169.254.169.254/latest/meta-data",
        "http://100.64.0.1/stream",
        "http://0.0.0.0/stream",
        "http://224.0.0.1/stream",
        "http://240.0.0.1/stream",
        "http://[::1]/stream",
        "http://[fe80::1]/stream",
        "http://[fc00::1]/stream",
        "http://[ff02::1]/stream",
        "http://[2001:db8::1]/stream",
        "http://[::ffff:127.0.0.1]/stream",
    ],
)
def test_public_url_validator_rejects_unsafe_syntax_and_literals(url):
    with pytest.raises(live_catalog.PublicHTTPURLError):
        live_catalog.validate_public_http_url(url)


def test_public_url_validator_accepts_public_literal_and_hostname():
    assert live_catalog.validate_public_http_url("  https://8.8.8.8/live.m3u8  ") == "https://8.8.8.8/live.m3u8"
    assert live_catalog.validate_public_http_url("https://example.com/live.m3u8") == "https://example.com/live.m3u8"


@pytest.mark.parametrize("answers", [("10.0.0.8",), ("10.0.0.8", "93.184.216.34")])
def test_public_url_validator_rejects_private_and_mixed_dns_answers(monkeypatch, answers):
    def fake_getaddrinfo(host, port, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (answer, port))
            for answer in answers
        ]

    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(live_catalog.PublicHTTPURLError):
        live_catalog.validate_public_http_url("https://private.example/stream")


def test_parse_m3u_drops_non_public_imported_streams():
    text = """#EXTM3U
#EXTINF:-1,Loopback
http://127.0.0.1:8080/private.m3u8
#EXTINF:-1,Metadata
http://169.254.169.254/latest/meta-data
#EXTINF:-1,Credentials
https://user:pass@example.com/private.m3u8
#EXTINF:-1,Public
https://example.com/public.m3u8
"""
    channels = parse_m3u(text, provider="安全测试")
    assert [channel.name for channel in channels] == ["Public"]
    assert channels[0].url == "https://example.com/public.m3u8"

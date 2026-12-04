"""Offline unit tests for COZONE v1.0.0 Music Hub, Podcast RSS, Netdisk Search & Open Ebook Sources.

Guarantees:
- Zero public network requests (enforced by an autouse socket guard).
- Covers backup gateway ordering, QQ search fallback, GDStudio/Meting stream fallback,
  >4 MB compressed RSS stream-prefix truncation, Atom podcast feeds, Xiaoyuzhou alias export,
  PanSou Origin/Referer + dead-mirror replacement + WP backup failover, Gutenberg Archive
  collection failover, transient 5xx retry, and strict per-adapter timeout isolation.
"""
from __future__ import annotations

import gzip
import io
import json
import socket
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
import urllib.request

import pytest

from cozone.core import book_providers as bp_mod
from cozone.core import free_music_hub as hub_mod
from cozone.core import netdisk_search_adapters as nd_mod
from cozone.core import podcast_rss as pod_mod
from cozone.core.aggregation_models import CatalogItem
from cozone.core.book_providers import (
    ArchiveBooksProvider,
    GutenbergProvider,
    StandardEbooksProvider,
    _extract_archive_pg_number,
)
from cozone.core.free_music_hub import (
    FreeMusicHub,
    FreeMusicTrack,
    FreePlaylistCard,
    _METING_ENDPOINTS,
    _is_valid_stream_url,
    featured_podcasts,
)
from cozone.core.live_catalog import PublicHTTPURLError
from cozone.core.media_transport import MediaCancelled, MediaTransportError
from cozone.core.music_playback import PlaybackError
from cozone.core.netdisk_search_adapters import (
    _PANSOU_BACKUP_ENDPOINTS,
    _PUBLIC_WP_BACKUP_ENDPOINTS,
    _http_fetch,
    _is_private_or_loopback_host,
    _search_html_detail_web,
    _search_public_wp_backups,
    parse_pansou_response,
    search_netdisk_sources,
)
from cozone.core.netdisk_search_models import NetdiskSource
from cozone.core.netdisk_source_health import NetdiskSourceCircuitBreaker
from cozone.core.podcast_rss import (
    BUILTIN_PODCAST_FEEDS,
    PODCAST_FEED_MIRRORS,
    PodcastParseError,
    _close_truncated_rss_xml,
    default_podcast_feeds,
    fetch_podcast_rss,
    fetch_xiaoyuzhou_episode,
    parse_podcast_rss,
    resolve_xiaoyuzhou_episode,
)
from cozone.core.qing_gateway import QingGateway


@pytest.fixture(autouse=True)
def _forbid_public_network(monkeypatch):
    """Fail immediately if any test attempts a real outbound socket or DNS call."""

    def _blocked(*args, **kwargs):
        raise AssertionError(f"Offline test attempted network socket call: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)


# ---------------------------------------------------------------------------
# 1. FreeMusicHub: Curated Catalog, QQ Search Fallback, Timeout Isolation & Gateways
# ---------------------------------------------------------------------------


def test_music_hub_curated_catalog_and_gateway_order(tmp_path):
    assert _METING_ENDPOINTS[0] == "https://api.qijieya.cn/meting/"
    assert "https://api.injahow.cn/meting/" in _METING_ENDPOINTS

    assert _is_valid_stream_url("https://m801.music.126.net/demo.flac") is True
    assert _is_valid_stream_url("http://music.163.com/404") is False
    assert _is_valid_stream_url("https://music.163.com/404/") is False
    assert _is_valid_stream_url("file:///etc/passwd") is False

    hub = FreeMusicHub(cache_path=tmp_path / "covers.json", hydrate_covers=False)
    cards = hub.featured_cards("all")
    assert len(cards) >= 22
    card_ids = {c.card_id for c in cards}
    assert {"qq-hot-top", "qq-taiwan-top", "qq-edm-top", "wy-hot-top", "qq-audiophile-hires"} <= card_ids

    pods = featured_podcasts()
    assert len(pods) >= 12
    pod_urls = {p.rss_url for p in pods}
    assert "https://feeds.storyfm.cn/storyfm.xml" in pod_urls
    assert "https://feeds.fireside.fm/shengdongjixi/rss" in pod_urls
    assert "https://anyway.fm/rss.xml" in pod_urls
    assert "https://pythonhunter.org/feed/audio.xml" in pod_urls


def test_music_hub_qq_fallback_smartbox_and_meting_supplement(tmp_path):
    hub = FreeMusicHub(cache_path=tmp_path / "covers.json", hydrate_covers=False)

    def _fake_http_json(url: str, *, referer: str = "", timeout: float = 3.5):
        if "smartbox_new.fcg" in url:
            assert referer == "https://y.qq.com/"
            return {
                "code": 0,
                "data": {
                    "album": {
                        "itemlist": [
                            {"mid": "002SoDYY36B375", "name": "民歌蔡琴", "singer": "蔡琴"},
                        ]
                    },
                    "song": {
                        "itemlist": [
                            {"mid": "003Oe15h0xi0z5", "name": "渡口", "singer": "蔡琴"},
                        ]
                    },
                },
            }
        if "api.i-meto.com/meting/api" in url:
            return [
                {
                    "title": "渡口",
                    "author": "蔡琴",
                    "url": "https://api.i-meto.com/meting/api?server=tencent&type=url&id=003Oe15h0xi0z5",
                },
                {
                    "title": "恰似你的温柔",
                    "author": "蔡琴",
                    "url": "https://api.i-meto.com/meting/api?server=tencent&type=url&id=001AbCdEf12345",
                },
            ]
        raise AssertionError(f"Unexpected URL: {url}")

    tracks = hub._search_qq_fallback("蔡琴 渡口", limit=10, http_get=_fake_http_json)
    assert len(tracks) == 2
    assert tracks[0].track_id == "qq:003Oe15h0xi0z5"
    assert tracks[0].album == "民歌蔡琴"
    assert "002SoDYY36B375" in tracks[0].cover_url
    assert tracks[1].track_id == "qq:001AbCdEf12345"


def test_music_hub_federated_search_isolates_slow_provider(tmp_path):
    class _FastProvider:
        def __init__(self, pid: str, item_id: str, title: str):
            self.info = SimpleNamespace(id=pid)
            self._item = CatalogItem(pid, item_id, "music", title, creators=("蔡琴",), duration=200)

        def search(self, query: str, **kwargs):
            return SimpleNamespace(items=(self._item,))

    class _SlowProvider:
        def __init__(self, pid: str):
            self.info = SimpleNamespace(id=pid)

        def search(self, query: str, **kwargs):
            time.sleep(1.5)
            return SimpleNamespace(items=())

    class _MixedRegistry:
        def providers(self):
            return [
                _FastProvider("qing_tx", "003Oe15h0xi0z5", "渡口"),
                _FastProvider("qing_wy", "211277", "被遗忘的时光"),
                _SlowProvider("qing_kw"),
            ]

    hub = FreeMusicHub(registry=_MixedRegistry(), cache_path=tmp_path / "covers.json", hydrate_covers=False)
    t0 = time.monotonic()
    tracks = hub.search_tracks("蔡琴", source_filter="all", limit=10, federated_timeout_s=0.18)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.75
    assert {t.source for t in tracks} == {"qq", "wy"}


def test_music_hub_secondary_meting_and_gdstudio_stream_fallbacks(tmp_path, monkeypatch):
    class _DeadQingOpener:
        def open(self, request, timeout=None):
            raise OSError("gateway unreachable")

    dead_gw = QingGateway(opener=_DeadQingOpener())

    class _EmptyRegistry:
        def providers(self):
            return []

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=dead_gw,
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )

    # Case 1: Meting first mirror returns /404 redirect (ignored), second mirror returns valid 302 audio stream
    class _FakeMetingOpener:
        def open(self, req, timeout=None):
            u = req.full_url
            if "qijieya.cn" in u:
                raise HTTPError(u, 302, "Found", {"Location": "http://music.163.com/404"}, None)
            raise HTTPError(u, 302, "Found", {"Location": "https://m801.music.126.net/real_320k.mp3"}, None)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: _FakeMetingOpener())
    tr_wy = FreeMusicTrack(track_id="wy:211277", source="wy", rid="211277", title="渡口", artist="蔡琴")
    res_m = hub.resolve_stream(tr_wy, quality="lossless")
    assert res_m.url == "https://m801.music.126.net/real_320k.mp3"
    assert res_m.fallback_used is True

    # Case 2: Both Meting mirrors fail -> GDStudio fallback resolves lossless FLAC (br=999)
    class _DeadMetingOpener:
        def open(self, req, timeout=None):
            raise OSError("meting down")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: _DeadMetingOpener())
    monkeypatch.setattr(
        hub,
        "_http_json_get",
        lambda url, **kw: {"url": "https://m801.music.126.net/gd_lossless.flac", "br": 999}
        if "br=999" in url
        else {},
    )
    res_gd = hub.resolve_stream(tr_wy, quality="lossless")
    assert res_gd.url == "https://m801.music.126.net/gd_lossless.flac"
    assert res_gd.actual_quality == "lossless"
    assert res_gd.codec == "flac"
    assert res_gd.fallback_used is True


def test_music_hub_stream_url_ssrf_guard_blocks_non_public_streams_and_redirects(tmp_path, monkeypatch):
    assert _is_valid_stream_url("https://m801.music.126.net/20261203/safe.flac") is True
    assert _is_valid_stream_url("http://dl.stream.qqmusic.qq.com/C400003Oe15h0xi0z5.m4a?vkey=abc") is True

    blocked_urls = (
        "http://127.0.0.1:8080/secret.mp3",
        "http://localhost:8000/secret.mp3",
        "http://sub.localhost/secret.mp3",
        "http://nas.local/secret.mp3",
        "http://metadata.internal/secret.mp3",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal.flac",
        "http://172.16.0.1/internal.mp3",
        "http://192.168.1.1/router.mp3",
        "http://100.64.0.1/cgnat.mp3",
        "http://224.0.0.1/multicast.mp3",
        "http://0.0.0.0/zero.mp3",
        "http://[::1]/loopback.mp3",
        "http://[::ffff:127.0.0.1]/mapped.mp3",
        "https://user:pass@m801.music.126.net/auth.mp3",
    )
    for bad in blocked_urls:
        assert _is_valid_stream_url(bad) is False, f"Expected SSRF stream rejection for {bad}"

    class _PoisonQingOpener:
        def open(self, request, timeout=None):
            raise OSError("qing offline")

    class _EmptyRegistry:
        def providers(self):
            return []

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=QingGateway(opener=_PoisonQingOpener()),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )

    # Meting 302 redirect to loopback/CGNAT on first mirror is rejected; second mirror public CDN succeeds
    class _SsrfMetingOpener:
        def open(self, req, timeout=None):
            u = req.full_url
            if "qijieya.cn" in u:
                raise HTTPError(u, 302, "Found", {"Location": "http://127.0.0.1:9100/admin.mp3"}, None)
            raise HTTPError(u, 302, "Found", {"Location": "https://m801.music.126.net/public_ok.mp3"}, None)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: _SsrfMetingOpener())
    tr_wy = FreeMusicTrack(track_id="wy:211277", source="wy", rid="211277", title="渡口", artist="蔡琴")
    res_safe = hub.resolve_stream(tr_wy, quality="exhigh")
    assert res_safe.url == "https://m801.music.126.net/public_ok.mp3"

    # If QingGateway, Meting, and GDStudio all return non-public URLs, resolve_stream fails closed
    class _AllPrivateMetingOpener:
        def open(self, req, timeout=None):
            raise HTTPError(req.full_url, 302, "Found", {"Location": "http://169.254.169.254/latest/meta-data/"}, None)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: _AllPrivateMetingOpener())
    monkeypatch.setattr(
        hub,
        "_get_gateway",
        lambda: QingGateway(opener=_PoisonQingOpener()),
    )
    monkeypatch.setattr(
        hub,
        "_http_json_get",
        lambda url, **kw: {"url": "http://100.64.0.1:8080/cgnat.flac", "br": 999},
    )
    with pytest.raises(PlaybackError):
        hub.resolve_stream(tr_wy, quality="lossless")

    # Podcast direct stream_url on private/loopback host also fails closed
    bad_pod = FreeMusicTrack(
        track_id="podcast:bad",
        source="podcast",
        rid="http://127.0.0.1:8080/private_ep.mp3",
        title="Bad Ep",
        artist="Test",
    )
    with pytest.raises(PlaybackError):
        hub.resolve_stream(bad_pod)


def test_music_hub_podcast_gzip_and_backup_rss_failover(tmp_path, monkeypatch):
    rss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
        "<channel><title>故事FM</title>"
        "<item><title>E919 测试单集</title><itunes:duration>25:30</itunes:duration>"
        '<enclosure url="https://cdn.storyfm.example/ep919.mp3" type="audio/mpeg"/></item>'
        "</channel></rss>"
    ).encode("utf-8")
    gz_payload = gzip.compress(rss_xml)
    seen_urls: list[str] = []

    class _FakeResp:
        def __init__(self, body: bytes, encoding: str = "gzip"):
            self._buf = io.BytesIO(body)
            self.headers = {"Content-Encoding": encoding}

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FailoverOpener:
        def open(self, req, timeout=None):
            seen_urls.append(req.full_url)
            if "feeds.storyfm.cn" in req.full_url:
                raise OSError("primary CDN reset")
            return _FakeResp(gz_payload, encoding="gzip")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: _FailoverOpener())
    hub = FreeMusicHub(cache_path=tmp_path / "covers.json", hydrate_covers=False)
    card = FreePlaylistCard(
        card_id="pod-storyfm",
        source="podcast",
        title="故事FM",
        subtitle="纪实故事",
        category="podcast",
        playlist_url="https://feeds.storyfm.cn/storyfm.xml",
        rss_url="https://feeds.storyfm.cn/storyfm.xml",
    )
    tracks = hub.load_card_tracks(card, limit=5)
    assert len(tracks) == 1
    assert tracks[0].title == "E919 测试单集"
    assert tracks[0].duration_s == 25 * 60 + 30
    assert seen_urls == [
        "https://feeds.storyfm.cn/storyfm.xml",
        "https://storyfm.cn/feed/episodes",
    ]


# ---------------------------------------------------------------------------
# 2. Podcast RSS & Xiaoyuzhou Parser Hardening
# ---------------------------------------------------------------------------


def test_podcast_rss_builtin_feeds_atom_truncated_xml_and_xiaoyuzhou_alias(monkeypatch):
    feeds = default_podcast_feeds()
    assert len(feeds) == len(BUILTIN_PODCAST_FEEDS) >= 12
    assert PODCAST_FEED_MIRRORS["https://storyfm.cn/feed/episodes"][0] == "https://feeds.storyfm.cn/storyfm.xml"
    assert PODCAST_FEED_MIRRORS["https://etw.fm/rss"][0] == "https://feeds.fireside.fm/shengdongjixi/rss"

    # Atom 1.0 feed with <link rel="enclosure">
    atom_xml = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Tech Atom Show</title>
      <logo>https://pod.example.org/logo.png</logo>
      <entry>
        <id>urn:ep:101</id>
        <title>Atom Episode 101</title>
        <published>2026-11-20T08:00:00Z</published>
        <summary>Deep dive into distributed storage.</summary>
        <link rel="alternate" href="https://pod.example.org/ep/101"/>
        <link rel="enclosure" type="audio/mp4" href="https://cdn.pod.example.org/ep101.m4a"/>
      </entry>
    </feed>"""
    atom_eps = parse_podcast_rss(atom_xml, source_url="https://pod.example.org/atom.xml")
    assert len(atom_eps) == 1
    assert atom_eps[0].title == "Atom Episode 101"
    assert atom_eps[0].audio_url == "https://cdn.pod.example.org/ep101.m4a"
    assert atom_eps[0].cover_url == "https://pod.example.org/logo.png"

    # Rejects XXE / DOCTYPE
    with pytest.raises(PodcastParseError):
        parse_podcast_rss('<?xml version="1.0"?><!DOCTYPE rss><rss/>')

    # Truncated >4MB RSS prefix closes cleanly at last complete </item>
    truncated = (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Big Show</title>'
        '<item><title>Complete Ep 1</title><enclosure url="https://cdn.example.org/1.mp3"/></item>'
        '<item><title>Cut Mid-Item<enclosure url="https://cdn.example.org/2.mp3"'
    )
    closed = _close_truncated_rss_xml(truncated)
    parsed_trunc = parse_podcast_rss(closed, source_url="https://example.org/feed.xml")
    assert len(parsed_trunc) == 1
    assert parsed_trunc[0].title == "Complete Ep 1"

    # Multi-byte UTF-8 Chinese sliced mid-character at byte boundary must stay UTF-8 (zero GB18030 mojibake)
    zh_bytes = "钟淑如：生死存亡的菜市场".encode("utf-8")[:-1]
    assert pod_mod._decode_payload(zh_bytes) == "钟淑如：生死存亡的菜市"

    # Live >4MB fallback path when fetch_document raises oversize MediaTransportError
    monkeypatch.setattr(pod_mod, "validate_public_http_url", lambda u, resolve_dns=False: u)
    monkeypatch.setattr(
        pod_mod,
        "fetch_document",
        lambda *a, **kw: (_ for _ in ()).throw(MediaTransportError("媒体元数据解压后超过上限")),
    )
    monkeypatch.setattr(pod_mod, "_stream_public_rss_prefix", lambda url, timeout=12: closed)
    oversize_eps = fetch_podcast_rss("https://storyfm.cn/feed/episodes", timeout=8)
    assert len(oversize_eps) == 1 and oversize_eps[0].title == "Complete Ep 1"

    # SSRF private URL rejected immediately
    monkeypatch.undo()
    with pytest.raises(PublicHTTPURLError):
        fetch_podcast_rss("http://127.0.0.1:8080/internal.xml", fetcher=lambda u: b"<rss/>")

    # fetch_xiaoyuzhou_episode alias matches resolve_xiaoyuzhou_episode (page_music.py contract)
    xyz_html = (
        '<html><head><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(
            {
                "props": {
                    "pageProps": {
                        "episode": {
                            "eid": "6740abc",
                            "title": "小宇宙测试单集",
                            "duration": 1820,
                            "podcast": {"title": "测试播客", "image": {"picUrl": "https://image.xyzcdn.net/cov.jpg"}},
                            "enclosure": {"url": "https://media.xyzcdn.net/ep6740.m4a"},
                        }
                    }
                }
            }
        )
        + "</script></head></html>"
    )
    ep1 = fetch_xiaoyuzhou_episode("https://www.xiaoyuzhoufm.com/episode/6740abc", fetcher=lambda u: xyz_html)
    ep2 = resolve_xiaoyuzhou_episode("https://www.xiaoyuzhoufm.com/episode/6740abc", fetcher=lambda u: xyz_html)
    assert ep1 == ep2
    assert ep1.audio_url == "https://media.xyzcdn.net/ep6740.m4a"
    assert ep1.duration_sec == 1820


# ---------------------------------------------------------------------------
# 3. Netdisk Search Adapters: Mirror Hardening, WP Failover & Timeout Isolation
# ---------------------------------------------------------------------------


def test_netdisk_pansou_headers_items_shape_and_wp_backups(monkeypatch):
    # Dead pansou.252035.xyz removed; working backups registered
    assert all("pansou.252035.xyz" not in u for u in _PANSOU_BACKUP_ENDPOINTS["pansou_public"])
    assert "https://so.252035.xyz/api/search" in _PANSOU_BACKUP_ENDPOINTS["pansou_public"]
    assert "https://pansou.top/api/search" in _PANSOU_BACKUP_ENDPOINTS["pansou_public"]
    assert len(_PUBLIC_WP_BACKUP_ENDPOINTS) >= 3

    # parse_pansou_response supports data.items list shape (pansou.top)
    ps_src = NetdiskSource(id="pansou_public", name="PanSou", kind="pansou_api", endpoint="https://so.252035.xyz/api/search")
    items_hits = parse_pansou_response(
        {
            "code": 200,
            "data": {
                "items": [
                    {"type": "quark", "url": "https://pan.quark.cn/s/item999", "title": "Archive.7z (1.2 GB)", "pwd": "abcd"}
                ]
            },
        },
        ps_src,
    )
    assert len(items_hits) == 1
    assert items_hits[0].platform == "quark" and items_hits[0].password == "abcd"

    # Public HTTPS PanSou attaches Origin & Referer; loopback self-hosted does NOT
    captured_headers: dict[str, dict] = {}

    def _spy_fetch(url, **kwargs):
        captured_headers[url] = dict(kwargs.get("headers") or {})
        return 200, json.dumps({"code": 0, "data": {"merged_by_type": {}}}), url

    local_ps = NetdiskSource(id="pansou_local", name="Local", kind="pansou_api", endpoint="http://127.0.0.1:8888/api/search")
    search_netdisk_sources([ps_src, local_ps], "PotPlayer", fetcher=_spy_fetch)
    assert captured_headers["https://so.252035.xyz/api/search"]["Origin"] == "https://so.252035.xyz"
    assert captured_headers["https://so.252035.xyz/api/search"]["Referer"] == "https://so.252035.xyz/"
    assert "Origin" not in captured_headers["http://127.0.0.1:8888/api/search"]

    # _search_public_wp_backups fails over from HTTP 502 primary to healthy secondary WP JSON mirror
    wp_sample = json.dumps(
        [
            {
                "id": 5793,
                "date": "2026-10-01T11:01:00",
                "title": {"rendered": "PotPlayer 便携版.7z"},
                "content": {
                    "rendered": '<p>大小：42 MB <a href="https://pan.quark.cn/s/ypj123">夸克</a> 提取码: 8899</p>'
                },
            }
        ]
    )

    def _wp_failover_fetch(url, **kwargs):
        if "ypojie.com" in url:
            return 502, "Bad Gateway", url
        return 200, wp_sample, url

    bk_hits = _search_public_wp_backups(
        NetdiskSource(id="pansearch_me", name="PanSearch", kind="pansearch_web", endpoint="https://www.pansearch.me/search"),
        "PotPlayer",
        {"quark", "baidu"},
        fetcher=_wp_failover_fetch,
    )
    assert len(bk_hits) == 1
    assert bk_hits[0].platform == "quark" and bk_hits[0].password == "8899"

    # Dead pansearch.me seamlessly routes to WP backups when live backup mode is enabled
    monkeypatch.setattr(nd_mod, "_allow_live_backup", lambda _f: True)
    monkeypatch.setattr(nd_mod, "_http_fetch", _wp_failover_fetch)
    ps_dead = NetdiskSource(id="pansearch_me", name="PanSearch", kind="pansearch_web", endpoint="https://www.pansearch.me/search")
    live_hits, live_states = search_netdisk_sources([ps_dead], "PotPlayer")
    assert live_states["pansearch_me"]["state"] == "ok"
    assert len(live_hits) == 1 and live_hits[0].url == "https://pan.quark.cn/s/ypj123"


def test_netdisk_federated_per_adapter_timeout_and_parallel_detail_isolation():
    fast_src = NetdiskSource(id="fast_wp", name="FastWP", kind="wp_json", endpoint="https://fast.example/wp-json/wp/v2/posts")
    slow_src = NetdiskSource(id="hung_ps", name="HungPS", kind="custom_json", endpoint="https://hung.example/api?kw={keyword}")
    cb = NetdiskSourceCircuitBreaker(fail_threshold=2, cooldown_seconds=30.0)
    partials: list[tuple[int, dict]] = []

    wp_body = json.dumps(
        [
            {
                "id": 1,
                "date": "2026-11-28T12:00:00",
                "title": {"rendered": "FastTool.exe"},
                "content": {"rendered": '<a href="https://wwa.lanzoum.com/iFast1">下载</a> 密码: 1234'},
            }
        ]
    )

    def _mixed_fetch(url, **kwargs):
        if "hung.example" in url:
            time.sleep(2.0)
            return 200, "[]", url
        return 200, wp_body, url

    t0 = time.monotonic()
    hits, states = search_netdisk_sources(
        [fast_src, slow_src],
        "FastTool",
        per_adapter_timeout=0.15,
        fetcher=_mixed_fetch,
        circuit_breaker=cb,
        on_partial=lambda h, st: partials.append((len(h), st)),
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.9
    assert len(hits) == 1 and hits[0].url == "https://wwa.lanzoum.com/iFast1"
    assert states["fast_wp"]["state"] == "ok"
    assert states["hung_ps"]["state"] == "error"
    assert "超时" in states["hung_ps"]["error"]
    assert cb.snapshot("hung_ps")["timeout_count"] == 1
    assert partials

    # Parallel detail-page fan-out isolates a stalled detail page without losing sibling detail hits
    det_src = NetdiskSource(id="det_web", name="Det", kind="html_detail_web", endpoint="https://det.example/?s={keyword}")
    search_html = (
        '<html><body><a href="/101.html">A</a><a href="/102.html">B</a><a href="/103.html">C</a></body></html>'
    )

    def _det_fetch(url, **kwargs):
        if "?s=" in url:
            return 200, search_html, url
        if "102.html" in url:
            time.sleep(1.5)
            return 200, "<html></html>", url
        idx = "101" if "101.html" in url else "103"
        return (
            200,
            f'<html><h1>Book {idx}.epub</h1><a href="https://pan.quark.cn/s/bk{idx}">Quark</a></html>',
            url,
        )

    t1 = time.monotonic()
    det_hits = _search_html_detail_web(
        det_src,
        "Book",
        {"quark"},
        proxy=None,
        timeout=0.55,
        stop=None,
        fetcher=_det_fetch,
    )
    assert (time.monotonic() - t1) < 0.95
    assert [h.url for h in det_hits] == ["https://pan.quark.cn/s/bk101", "https://pan.quark.cn/s/bk103"]


def test_netdisk_ssrf_cgnat_multicast_reserved_redirect_guard_and_self_hosted_pansou(monkeypatch):
    for non_global in (
        "http://100.64.0.1/api/search",
        "http://100.127.255.254/api/search",
        "http://224.0.0.1/api",
        "http://240.0.0.1/api",
        "http://0.0.0.0/api",
        "http://[::ffff:100.64.0.1]/api",
        "http://[64:ff9b::100.64.0.1]/api",
        "http://127.0.0.1:8888/api/search",
        "http://192.168.1.50:8888/api/search",
        "http://localhost./api/search",
        "http://pansou.home.arpa/api/search",
    ):
        assert _is_private_or_loopback_host(non_global) is True, f"Expected non-global classification for {non_global}"

    assert _is_private_or_loopback_host("http://100.63.255.254/api") is False
    assert _is_private_or_loopback_host("https://so.252035.xyz/api/search") is False

    # Non-self-hosted source directly targeting CGNAT/multicast is rejected before any session call
    with pytest.raises(ValueError, match="禁止访问"):
        _http_fetch("http://100.64.0.1/api", allow_private=False)
    with pytest.raises(ValueError, match="禁止访问"):
        _http_fetch("http://224.0.0.1/api", allow_private=False)

    request_log: list[tuple[str, bool]] = []

    class _FakeHttpResp:
        def __init__(self, status_code: int, url: str, headers: dict[str, str], body: bytes = b"{}"):
            self.status_code = status_code
            self.url = url
            self.headers = headers
            self.encoding = "utf-8"
            self._body = body

        def iter_content(self, chunk_size: int = 16384):
            yield self._body

        def close(self):
            return None

    class _FakeSession:
        def __init__(self, responder):
            self.trust_env = True
            self._responder = responder

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def request(self, *, method, url, **kwargs):
            request_log.append((url, self.trust_env))
            return self._responder(url)

    # Public PanSou endpoint (even with allow_private=True) MUST block 302 redirect into CGNAT / multicast / reserved
    for redirect_target in (
        "http://100.64.0.1:8888/internal",
        "http://224.0.0.1/multicast",
        "http://240.0.0.1/reserved",
    ):
        request_log.clear()
        monkeypatch.setattr(
            nd_mod.requests,
            "Session",
            lambda tgt=redirect_target: _FakeSession(
                lambda u: _FakeHttpResp(302, u, {"Location": tgt})
            ),
        )
        with pytest.raises(ValueError, match="重定向"):
            _http_fetch("https://public-pansou.example/api/search", method="POST", allow_private=True)
        assert request_log == [("https://public-pansou.example/api/search", True)]

    # Self-hosted LAN / loopback / Tailscale CGNAT PanSou with allow_private=True keeps working & bypasses system proxy
    for self_hosted_url in (
        "http://127.0.0.1:8888/api/search",
        "http://192.168.1.20:8888/api/search",
        "http://100.64.1.2:8888/api/search",
    ):
        request_log.clear()
        ok_body = json.dumps({"code": 0, "data": {"merged_by_type": {}}}).encode("utf-8")
        monkeypatch.setattr(
            nd_mod.requests,
            "Session",
            lambda: _FakeSession(
                lambda u: _FakeHttpResp(200, u, {"Content-Type": "application/json"}, ok_body)
            ),
        )
        status, body_text, final_u = _http_fetch(self_hosted_url, method="POST", allow_private=True)
        assert status == 200
        assert final_u == self_hosted_url
        assert '"code": 0' in body_text
        assert request_log == [(self_hosted_url, False)]


# ---------------------------------------------------------------------------
# 4. Open Ebook Providers: Gutenberg Archive Failover & Transient Retry
# ---------------------------------------------------------------------------


def test_gutenberg_archive_collection_failover_and_id_extraction():
    assert _extract_archive_pg_number({"external-identifier": ["urn:gutenberg:1342"]}) == "1342"
    assert _extract_archive_pg_number({"call_number": "gutenberg etext# 26301"}) == "26301"
    assert _extract_archive_pg_number({"source": "https://www.gutenberg.org/ebooks/84"}) == "84"
    assert _extract_archive_pg_number({"identifier": "prideandprejudic01342gut"}) == "1342"
    # Conflicting PG numbers across metadata fields must fail closed (return None)
    assert (
        _extract_archive_pg_number(
            {"external-identifier": "urn:gutenberg:1342", "source": "https://www.gutenberg.org/ebooks/99"}
        )
        is None
    )

    ia_payload_p1 = {
        "response": {
            "numFound": 25,
            "docs": [
                {
                    "identifier": "prideandprejudic01342gut",
                    "title": "Pride and Prejudice",
                    "creator": ["Austen, Jane"],
                    "language": "eng",
                    "external-identifier": "urn:gutenberg:1342",
                    "call_number": "gutenberg etext# 1342",
                },
                {
                    "identifier": "conflicting99gut",
                    "title": "Bad Conflict",
                    "external-identifier": "urn:gutenberg:1342",
                    "source": "https://www.gutenberg.org/ebooks/99",
                },
            ],
        }
    }
    ia_payload_p2 = {
        "response": {
            "numFound": 25,
            "docs": [
                {
                    "identifier": "emma00158gut",
                    "title": "Emma",
                    "creator": "Jane Austen",
                    "language": "en",
                    "call_number": "gutenberg etext# 158",
                }
            ],
        }
    }
    rdf_1342 = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<rdf:RDF xml:base="http://www.gutenberg.org/" '
        b'xmlns:dcterms="http://purl.org/dc/terms/" '
        b'xmlns:pgterms="http://www.gutenberg.org/2009/pgterms/" '
        b'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        b'<pgterms:ebook rdf:about="ebooks/1342">'
        b"<dcterms:title>Pride and Prejudice</dcterms:title>"
        b"<dcterms:rights>Public domain in the USA.</dcterms:rights>"
        b"</pgterms:ebook></rdf:RDF>"
    )
    dir_1342 = b'<a href="pg1342.epub">pg1342.epub</a> 01-Jan-2025 12:00 543210\n'

    calls: list[str] = []

    def _failover_fetch(url: str, **kwargs):
        calls.append(url)
        host = (urlsplit(url).hostname or "").lower()
        if host in ("gutendex.com", "www.gutenberg.org"):
            raise MediaTransportError("媒体请求超过总时限")
        if host == "archive.org":
            qs = parse_qs(urlsplit(url).query)
            assert "collection:(gutenberg)" in qs["q"][0]
            body = ia_payload_p2 if qs.get("page") == ["2"] else ia_payload_p1
            return SimpleNamespace(body=json.dumps(body).encode("utf-8"), url=url, content_type="application/json")
        if url.endswith("pg1342.rdf"):
            return SimpleNamespace(body=rdf_1342, url=url, content_type="application/rdf+xml")
        if url.endswith("/cache/epub/1342/"):
            return SimpleNamespace(body=dir_1342, url=url, content_type="text/html")
        raise AssertionError(f"Unexpected URL: {url}")

    pg = GutenbergProvider(_failover_fetch, allow_fallback=True)
    page1 = pg.search("Pride and Prejudice", limit=5, timeout=12)
    assert len(page1.items) == 1
    assert page1.items[0].item_id == "1342"
    assert page1.items[0].source_url == "https://www.gutenberg.org/ebooks/1342"
    assert page1.next_cursor == "ia_pg:2"

    # Follow fallback page 2 cursor
    page2 = pg.search("Pride and Prejudice", cursor=page1.next_cursor, limit=5, timeout=12)
    assert len(page2.items) == 1 and page2.items[0].item_id == "158"

    # Detail still verifies official listed mirror files on gutenberg.pglaf.org
    opts = pg.detail(page1.items[0], timeout=12)
    assert len(opts) == 1 and opts[0].downloadable and opts[0].format == "epub"
    assert opts[0].url == "https://gutenberg.pglaf.org/cache/epub/1342/pg1342.epub"

    # OPDS contact mode also fails over cleanly on 503 MediaTransportError when allow_fallback=True
    pg_opds = GutenbergProvider(
        _failover_fetch,
        contact="https://reader-library.org/contact",
        allow_fallback=True,
    )
    opds_fb = pg_opds.search("Pride and Prejudice", limit=5, timeout=12)
    assert len(opds_fb.items) == 1 and opds_fb.items[0].item_id == "1342"

    # Cancellation never triggers fallback
    with pytest.raises(MediaCancelled):
        pg.search("Pride", cancel=lambda: True)


def test_ebook_providers_transient_retry_and_slot_full_fast_fail(monkeypatch):
    monkeypatch.setattr(bp_mod.time, "sleep", lambda _s: None)

    # ArchiveBooksProvider recovers when 1st attempt raises transient MediaTransportError
    attempts = [0]

    def _flaky_ia_fetch(url: str, **kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            raise MediaTransportError("媒体返回HTTP 503")
        payload = {
            "response": {
                "numFound": 1,
                "docs": [{"identifier": "sherlock-1", "title": "Sherlock Holmes", "creator": "Arthur Conan Doyle"}],
            }
        }
        return SimpleNamespace(body=json.dumps(payload).encode("utf-8"), url=url, content_type="application/json")

    ia = ArchiveBooksProvider(_flaky_ia_fetch, retry_transient=True)
    sp = ia.search("Sherlock", limit=5, timeout=20)
    assert attempts[0] == 2
    assert len(sp.items) == 1 and sp.items[0].item_id == "sherlock-1"

    # Slot-exhaustion MediaTransportError ("请求槽已满") fails fast without sleeping/retrying
    slot_calls = [0]

    def _slot_full_fetch(url: str, **kwargs):
        slot_calls[0] += 1
        raise MediaTransportError("媒体后台物理请求槽已满")

    ia_full = ArchiveBooksProvider(_slot_full_fetch, retry_transient=True)
    with pytest.raises(MediaTransportError, match="请求槽已满"):
        ia_full.search("Sherlock", limit=5)
    assert slot_calls[0] == 1

    # StandardEbooksProvider recovers on transient 1st-attempt MediaTransportError
    se_attempts = [0]
    se_url = "https://standardebooks.org/ebooks/arthur-conan-doyle/the-adventures-of-sherlock-holmes"
    se_html = (
        '<main><form rel="search" method="GET" action="/ebooks">'
        '<input name="query" value="Sherlock"></form><ol class="ebooks-list">'
        f'<li typeof="schema:Book" about="{se_url}"><p><a property="schema:url" '
        f'href="{se_url}">The Adventures of Sherlock Holmes</a></p>'
        '<p property="schema:author">Arthur Conan Doyle</p></li></ol></main>'
    ).encode("utf-8")

    def _flaky_se_fetch(url: str, **kwargs):
        se_attempts[0] += 1
        if se_attempts[0] == 1:
            raise MediaTransportError("媒体返回HTTP 502")
        return SimpleNamespace(body=se_html, url=url, content_type="text/html")

    se = StandardEbooksProvider(_flaky_se_fetch, retry_transient=True)
    se_page = se.search("Sherlock", limit=5, timeout=20)
    assert se_attempts[0] == 2
    assert len(se_page.items) == 1
    assert se_page.items[0].title == "The Adventures of Sherlock Holmes"

    # _fetch_pglaf_rdf handles application/octet-stream RDF bytes and rejects invalid paths
    sample_rdf = b'<?xml version="1.0"?><rdf:RDF/>'

    class _FakeRdfResp:
        status = 200

        def read(self, _n=-1):
            return sample_rdf

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeRdfOpener:
        def open(self, req, timeout=None):
            return _FakeRdfResp()

    rdf_res = bp_mod._fetch_pglaf_rdf(
        "https://gutenberg.pglaf.org/cache/epub/1342/pg1342.rdf",
        opener_factory=_FakeRdfOpener,
    )
    assert rdf_res.body == sample_rdf and rdf_res.content_type == "application/rdf+xml"
    with pytest.raises(MediaTransportError):
        bp_mod._fetch_pglaf_rdf("https://gutenberg.pglaf.org/cache/epub/1342/pg9999.rdf", opener_factory=_FakeRdfOpener)
    assert hub_mod is not None

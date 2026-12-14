"""COZONE Studio v1.1.0 S14 offline verification suite.

Covers:
1. ``music.haitangw.cc`` HTTP 403 / 5xx 15-minute circuit breaker: first failure trips cooldown
   and subsequent calls skip ``haitangw`` in ``< 5ms`` directly to ``gdstudio`` (999/740/320)
   and Meting high-bitrate fallback.
2. Multi-node Meting cluster (``qijieya`` / ``i-meto`` / ``injahow``): explicit ``server=``
   enforcement, ``24 bytes`` empty-shell detection, and per-node HTTP 403/empty cooldown failover.
3. Public & lossless archive expansion: ``DeezerPublicMusicProvider``, ``ITunesMusicProvider``,
   ``LiveMusicArchiveProvider`` (etree FLAC live concerts), metadata enrichment, and preview fallback.
4. ``LRCLIB`` (``https://lrclib.net/api/search``) ``syncedLyrics`` ``<= 5s`` duration precision
   scoring, word-by-word tag cleanup, ``plainLyrics`` graceful fallback, and concurrent dual-insurance.
5. ``5+`` multi-active federated search ``< 1.0s`` first-wave fast return under hung stragglers.
"""
from __future__ import annotations

import io
import json
import socket
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
import urllib.request

import pytest

from cozone.core import free_music_hub as hub_mod
from cozone.core import music_lyrics as lrc_mod
from cozone.core import music_providers as mp_mod
from cozone.core import qing_music_provider as qing_mod
from cozone.core.aggregation_models import CatalogItem, select_best_option
from cozone.core.free_music_hub import (
    FreeMusicHub,
    FreeMusicTrack,
    _METING_ENDPOINTS,
    build_meting_request_url,
    ensure_meting_server_param,
    featured_live_music_archive,
    is_music_node_tripped,
    reset_music_node_breakers,
)
from cozone.core.media_transport import MediaCancelled, MediaTransportError, MetadataResponse
from cozone.core.music_lyrics import (
    clear_lyrics_cache,
    fetch_lyrics_for_track,
    plain_lyrics_to_lrc_lines,
    score_lrclib_candidate,
    select_best_lrclib_lyrics,
)
from cozone.core.music_providers import (
    DeezerPublicMusicProvider,
    ITunesMusicProvider,
    LiveMusicArchiveProvider,
    MusicProviderError,
)
from cozone.core.qing_gateway import QingGateway
from cozone.core.qing_music_provider import (
    HAITANGW_COOLDOWN_S,
    HAITANGW_HOST,
    QingLineProvider,
    is_qing_node_tripped,
    reset_qing_circuit_breakers,
)


@pytest.fixture(autouse=True)
def _isolated_offline_state(monkeypatch: pytest.MonkeyPatch):
    """Block all real network I/O and reset music circuit breakers & lyrics cache per test."""

    def _forbid_network(*args, **kwargs):
        raise AssertionError(f"S14 offline test attempted real socket/DNS call: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)
    reset_music_node_breakers()
    reset_qing_circuit_breakers()
    clear_lyrics_cache()
    yield
    reset_music_node_breakers()
    reset_qing_circuit_breakers()
    clear_lyrics_cache()


# ============================================================================
# 1. haitangw HTTP 403 / 5xx 15-Minute Fast Circuit Breaker (< 5ms to GDStudio)
# ============================================================================


def test_haitangw_403_trips_15min_breaker_and_subsequent_requests_skip_under_5ms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First haitangw 403 trips 15-min memory; second request skips in <5ms straight to gdstudio."""
    haitangw_hits = 0
    gd_tiers_requested: list[str] = []

    def _fetch(url: str, **_kwargs):
        nonlocal haitangw_hits
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if parsed.hostname == HAITANGW_HOST:
            haitangw_hits += 1
            if haitangw_hits > 1:
                # If breaker failed to skip, sleep 50ms so timing assertion also catches it
                time.sleep(0.05)
            return MetadataResponse(url, b"<html>403 Forbidden</html>", "text/html", status=403)
        if parsed.hostname == "music-api.gdstudio.xyz":
            br = qs["br"][0]
            gd_tiers_requested.append(br)
            if br == "999":
                payload = {"url": "https://m801.music.126.net/lossless_999.flac", "br": 1411, "size": 42000000}
            elif br == "740":
                payload = {"url": "https://m801.music.126.net/lossless_740.flac", "br": 980, "size": 31000000}
            elif br == "320":
                payload = {"url": "https://m701.music.126.net/high_320.mp3", "br": 320, "size": 9600000}
            else:
                payload = {}
            return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")
        raise AssertionError(f"Unexpected URL in haitangw breaker test: {url}")

    class _ShouldSkipGateway:
        def __init__(self):
            self.calls = 0

        def resolve(self, *_a, **_kw):
            self.calls += 1
            time.sleep(0.05)
            raise qing_mod.QingGatewayError("青听音乐网关访问券已失效")

    gw = _ShouldSkipGateway()
    provider = QingLineProvider(
        source_id="wy",
        provider_id="qing_wy",
        name="小云源",
        fetch=_fetch,
        gateway=gw,
    )
    item1 = CatalogItem("qing_wy", "186016", "music", "晴天", creators=("周杰伦",), duration=269)
    item2 = CatalogItem("qing_wy", "185811", "music", "七里香", creators=("周杰伦",), duration=299)

    # Request 1: hits music.haitangw.cc once -> gets 403 -> trips breaker & resolves via gdstudio
    assert is_qing_node_tripped(HAITANGW_HOST) is False
    opts1 = provider.detail(item1)
    assert haitangw_hits == 1
    assert gw.calls == 0  # Gateway skipped immediately once quality_sizes saw haitangw 403
    assert is_qing_node_tripped(HAITANGW_HOST) is True
    best1 = select_best_option(opts1)
    assert best1 is not None and best1.format == "FLAC" and best1.quality.lossless is True
    assert "999" in gd_tiers_requested and "740" in gd_tiers_requested and "320" in gd_tiers_requested

    # Request 2 (even on a brand-new QingLineProvider instance): < 5ms fast skip straight to gdstudio!
    provider2 = QingLineProvider(
        source_id="wy",
        provider_id="qing_wy",
        name="小云源",
        fetch=_fetch,
        gateway=gw,
    )
    gd_tiers_requested.clear()
    t0 = time.perf_counter()
    opts2 = provider2.detail(item2)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert haitangw_hits == 1, "Circuit-broken haitangw node must receive 0 requests during 15-min cooldown"
    assert gw.calls == 0
    assert elapsed_ms < 5.0, f"Expected <5ms circuit-broken resolution to gdstudio, took {elapsed_ms:.2f}ms"
    assert [o.format for o in opts2] == ["FLAC", "FLAC", "MP3"]

    # Advance monotonic clock past 15 minutes (HAITANGW_COOLDOWN_S = 900s) -> cooldown expires cleanly
    base_now = time.monotonic()
    monkeypatch.setattr(qing_mod.time, "monotonic", lambda: base_now + HAITANGW_COOLDOWN_S + 1.0)
    assert is_qing_node_tripped(HAITANGW_HOST) is False


def test_haitangw_transport_403_and_gdstudio_outage_fall_back_to_meting_pool(tmp_path) -> None:
    """MediaTransportError('媒体返回HTTP 403') also trips breaker; if gdstudio is empty, Meting resolves."""
    seen_urls: list[str] = []

    def _fetch(url: str, **_kwargs):
        seen_urls.append(url)
        host = urlsplit(url).hostname
        if host == HAITANGW_HOST:
            raise MediaTransportError("媒体返回HTTP 403")
        if host == "music-api.gdstudio.xyz":
            return MetadataResponse(url, b"{}", "application/json")
        if host == "api.qijieya.cn":
            raise MediaTransportError("媒体返回HTTP 502")
        if host == "api.i-meto.com":
            qs = parse_qs(urlsplit(url).query)
            assert qs.get("server") == ["netease"]
            body = [{"title": "渡口", "author": "蔡琴", "url": "https://m801.music.126.net/meting_fallback.flac"}]
            return MetadataResponse(url, json.dumps(body).encode("utf-8"), "application/json")
        raise AssertionError(f"Unexpected URL: {url}")

    class _DummyGw:
        def resolve(self, *_a, **_kw):
            raise AssertionError("Should not call gateway after haitangw 403")

    provider = QingLineProvider(
        source_id="wy",
        provider_id="qing_wy",
        name="小云源",
        fetch=_fetch,
        gateway=_DummyGw(),
        meting_fallback=True,
    )
    item = CatalogItem("qing_wy", "211277", "music", "渡口", creators=("蔡琴",))
    opts = provider.detail(item)
    assert is_qing_node_tripped(HAITANGW_HOST) is True
    assert is_qing_node_tripped("api.qijieya.cn") is True
    assert len(opts) == 1
    assert opts[0].url == "https://m801.music.126.net/meting_fallback.flac"
    assert opts[0].format == "FLAC"

    # FreeMusicHub.resolve_stream also skips QingGateway immediately when haitangw is tripped (< 5ms)
    class _SlowQingOpener:
        def open(self, *_a, **_kw):
            time.sleep(0.2)
            raise OSError("should be skipped by haitangw circuit breaker")

    class _EmptyReg:
        def providers(self):
            return []

    hub = FreeMusicHub(
        registry=_EmptyReg(),
        gateway=QingGateway(opener=_SlowQingOpener()),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    hub._http_json_get = lambda u, **_kw: (  # type: ignore[method-assign]
        {"url": "https://m801.music.126.net/gd_740_lossless.flac", "br": 740}
        if "br=740" in u
        else {}
    )
    t0 = time.perf_counter()
    stream = hub.resolve_stream(
        FreeMusicTrack("wy:211277", "wy", "211277", "渡口", "蔡琴"),
        quality="lossless",
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 5.0, f"Expected <5ms FreeMusicHub skip to gdstudio 740 ladder, took {elapsed_ms:.2f}ms"
    assert stream.url == "https://m801.music.126.net/gd_740_lossless.flac"
    assert stream.actual_quality == "lossless"
    assert stream.codec == "flac"


# ============================================================================
# 2. injahow Explicit server= Fix, 24-Byte Empty Shell & Multi-Node Meting Pool
# ============================================================================


def test_injahow_explicit_server_param_and_24b_empty_shell_circuit_failover(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Meting pool enforces explicit server= param, trips 403 & 24B empty shells, and switches in <5ms."""
    assert "https://api.qijieya.cn/meting/" in _METING_ENDPOINTS
    assert "https://api.i-meto.com/meting/api" in _METING_ENDPOINTS
    assert "https://api.injahow.cn/meting/" in _METING_ENDPOINTS

    # Missing server= is always auto-completed
    fixed_url = ensure_meting_server_param("https://api.injahow.cn/meting/?type=playlist&id=3778678")
    assert parse_qs(urlsplit(fixed_url).query)["server"] == ["netease"]
    built = build_meting_request_url("https://api.injahow.cn/meting/", server="wy", req_type="playlist", item_id="3778678")
    assert parse_qs(urlsplit(built).query)["server"] == ["netease"]

    hub = FreeMusicHub(cache_path=tmp_path / "covers.json", hydrate_covers=False)
    hit_counts = {"qijieya": 0, "imeto": 0, "injahow": 0}

    def _fake_meting_http(url: str, *, referer: str = "", timeout: float = 2.5):
        _ = (referer, timeout)
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        # Every Meting request MUST carry explicit server=
        srv = (qs.get("server") or [""])[0]
        if not srv:
            # Simulate real injahow 24-byte empty shell when server= is omitted!
            return b'{"error":"empty server"}'  # exactly 24 bytes

        if "qijieya.cn" in (parsed.hostname or ""):
            hit_counts["qijieya"] += 1
            raise HTTPError(url, 403, "Forbidden", {}, None)
        if "i-meto.com" in (parsed.hostname or ""):
            hit_counts["imeto"] += 1
            # Simulate a 24-byte empty-shell response body
            return b"[]                      "  # 24 bytes empty array shell
        if "injahow.cn" in (parsed.hostname or ""):
            hit_counts["injahow"] += 1
            assert srv == "netease"
            return json.dumps(
                [
                    {
                        "name": "海屿你",
                        "artist": "马也_Crabbit",
                        "url": "https://api.injahow.cn/meting/?server=netease&type=url&id=1951069525",
                        "pic": "https://p2.music.126.net/cover_hd.jpg",
                    },
                    {
                        "name": "晴天",
                        "artist": "周杰伦",
                        "url": "https://api.injahow.cn/meting/?server=netease&type=url&id=186016",
                        "pic": "https://p2.music.126.net/qingtian.jpg",
                    },
                ]
            ).encode("utf-8")
        raise AssertionError(f"Unexpected Meting URL: {url}")

    # NetEase official playlist endpoint fails -> falls back to Meting multi-node playlist pool
    monkeypatch.setattr(
        hub_mod.music_playlists,
        "fetch_playlist",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("official playlist rate limited")),
    )
    tracks1 = hub.search_tracks("https://music.163.com/playlist?id=3778678", http_get=_fake_meting_http)
    assert len(tracks1) == 2
    assert tracks1[0].track_id == "wy:1951069525"
    assert tracks1[1].track_id == "wy:186016"
    assert hit_counts == {"qijieya": 1, "imeto": 1, "injahow": 1}
    assert is_music_node_tripped("https://api.qijieya.cn/meting/") is True
    assert is_music_node_tripped("https://api.i-meto.com/meting/api") is True
    assert is_music_node_tripped("https://api.injahow.cn/meting/") is False

    # Second request skips tripped qijieya (403) & i-meto (24B shell) in < 5ms straight to healthy injahow!
    t0 = time.perf_counter()
    tracks2 = hub.search_tracks("https://music.163.com/playlist?id=19723756", http_get=_fake_meting_http)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(tracks2) == 2
    assert elapsed_ms < 5.0
    assert hit_counts == {"qijieya": 1, "imeto": 1, "injahow": 2}

    # Stream URL resolution via Meting also trips 24B empty shell / 403 and routes with explicit server=tencent
    reset_music_node_breakers()
    stream_calls: list[str] = []

    class _FakeResp:
        def __init__(self, body: bytes, status: int = 200, headers: dict | None = None):
            self._buf = io.BytesIO(body)
            self.status = status
            self.headers = headers or {"Content-Type": "application/json"}

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class _MetingStreamOpener:
        def open(self, req, timeout=None):
            _ = timeout
            u = req.full_url
            stream_calls.append(u)
            qs = parse_qs(urlsplit(u).query)
            assert qs.get("server") == ["tencent"]
            if "qijieya.cn" in u:
                raise HTTPError(u, 403, "Forbidden", {}, None)
            if "i-meto.com" in u:
                return _FakeResp(b'{"msg":"empty"}         ')  # 24B empty shell
            raise HTTPError(u, 302, "Found", {"Location": "https://dl.stream.qqmusic.qq.com/M8000039MnYb0qxYhV.mp3"}, None)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _MetingStreamOpener())
    resolved = hub._try_resolve_via_meting("qq", "0039MnYb0qxYhV")
    assert resolved is not None
    assert resolved.url == "https://dl.stream.qqmusic.qq.com/M8000039MnYb0qxYhV.mp3"
    assert is_music_node_tripped("api.qijieya.cn") is True
    assert is_music_node_tripped("api.i-meto.com") is True


# ============================================================================
# 3. Deezer Public Search, iTunes High-Res Metadata & IA Live Music Archive
# ============================================================================


def test_deezer_itunes_and_live_music_archive_providers_and_hub_integration(tmp_path) -> None:
    """Verify Deezer, iTunes (text/javascript + 600x600 artwork), and IA Live Music Archive FLAC."""
    # 3a. DeezerPublicMusicProvider search + preview detail
    dz_calls: list[str] = []

    def _dz_fetch(url: str, **_kw):
        dz_calls.append(url)
        if "/search?" in url:
            body = {
                "data": [
                    {
                        "id": 2602481492,
                        "readable": True,
                        "title": "晴天",
                        "duration": 269,
                        "link": "https://www.deezer.com/track/2602481492",
                        "preview": "https://cdns-preview-d.dzcdn.net/stream/c-demo.mp3",
                        "artist": {"name": "周杰伦"},
                        "album": {
                            "title": "叶惠美",
                            "cover_xl": "https://e-cdns-images.dzcdn.net/images/cover/abc/1000x1000.jpg",
                        },
                    }
                ],
                "total": 1,
            }
            return MetadataResponse(url, json.dumps(body).encode("utf-8"), "application/json")
        body = {
            "id": 2602481492,
            "readable": True,
            "preview": "https://cdns-preview-d.dzcdn.net/stream/c-demo.mp3",
        }
        return MetadataResponse(url, json.dumps(body).encode("utf-8"), "application/json")

    dz_prov = DeezerPublicMusicProvider(fetch=_dz_fetch)
    dz_page = dz_prov.search("周杰伦 晴天", limit=5)
    assert len(dz_page.items) == 1
    assert dz_page.items[0].artwork_url.endswith("1000x1000.jpg")
    (dz_opt,) = dz_prov.detail(dz_page.items[0])
    assert dz_opt.availability == "preview" and dz_opt.format == "MP3"
    assert dz_opt.url == "https://cdns-preview-d.dzcdn.net/stream/c-demo.mp3"

    # 3b. ITunesMusicProvider search (Content-Type: text/javascript) + 600x600bb upgrade + lookup detail
    def _it_fetch(url: str, **_kw):
        if "/search?" in url:
            body = {
                "resultCount": 1,
                "results": [
                    {
                        "trackId": 1440857781,
                        "trackName": "Hotel California",
                        "artistName": "Eagles",
                        "collectionName": "Hotel California (Remastered)",
                        "trackTimeMillis": 391376,
                        "releaseDate": "1976-12-08T08:00:00Z",
                        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music115/v4/ab/100x100bb.jpg",
                        "previewUrl": "https://audio-ssl.itunes.apple.com/itunes-assets/AudioPreview125/demo.plus.aac.p.m4a",
                        "trackViewUrl": "https://music.apple.com/us/album/hotel-california/1440857750?i=1440857781",
                    }
                ],
            }
            return MetadataResponse(url, json.dumps(body).encode("utf-8"), "text/javascript; charset=utf-8")
        body = {
            "resultCount": 1,
            "results": [
                {
                    "trackId": 1440857781,
                    "previewUrl": "https://audio-ssl.itunes.apple.com/itunes-assets/AudioPreview125/demo.plus.aac.p.m4a",
                }
            ],
        }
        return MetadataResponse(url, json.dumps(body).encode("utf-8"), "text/javascript; charset=utf-8")

    it_prov = ITunesMusicProvider(fetch=_it_fetch)
    it_page = it_prov.search("Eagles Hotel California", limit=3)
    assert len(it_page.items) == 1
    assert "600x600bb.jpg" in it_page.items[0].artwork_url
    assert it_page.items[0].year == "1976"
    (it_opt,) = it_prov.detail(it_page.items[0])
    assert it_opt.availability == "preview" and it_opt.format == "M4A"

    # 3c. LiveMusicArchiveProvider scopes query to collection:(etree) & prioritizes lossless FLAC
    lma_queries: list[str] = []

    def _lma_fetch(url: str, **_kw):
        qs = parse_qs(urlsplit(url).query)
        lma_queries.append(qs["q"][0])
        body = {
            "response": {
                "numFound": 1,
                "docs": [
                    {
                        "identifier": "gd1977-05-08.sbd.flac16",
                        "title": "Grateful Dead Live at Barton Hall 1977-05-08",
                        "creator": ["Grateful Dead"],
                        "year": 1977,
                        "format": ["24bit Flac", "Flac", "VBR MP3"],
                    }
                ],
            }
        }
        return MetadataResponse(url, json.dumps(body).encode("utf-8"), "application/json")

    lma_prov = LiveMusicArchiveProvider(fetch=_lma_fetch)
    lma_page = lma_prov.search("Grateful Dead", limit=5)
    assert len(lma_page.items) == 1
    assert "collection:(etree)" in lma_queries[0]

    # 3d. FreeMusicHub Live Music Archive discovery cards, FLAC track loader & metadata enrichment
    hub = FreeMusicHub(cache_path=tmp_path / "covers.json", hydrate_covers=False)
    lma_cards = hub.featured_cards("live_flac")
    assert len(lma_cards) >= 3
    assert lma_cards == featured_live_music_archive()

    def _hub_ia_http(url: str, **_kw):
        if "advancedsearch.php" in url:
            return {
                "response": {
                    "docs": [
                        {
                            "identifier": "jazz1998-07-12.flac16",
                            "title": "Acoustic Jazz Trio Live in Montreux",
                            "creator": ["Acoustic Jazz Trio"],
                        }
                    ]
                }
            }
        if "/metadata/jazz1998-07-12.flac16" in url:
            return {
                "files": [
                    {"name": "d1t01_autumn_leaves.flac", "title": "Autumn Leaves (Live)", "length": "06:45"},
                    {"name": "d1t01_autumn_leaves.mp3", "title": "Autumn Leaves (MP3)", "length": "06:45"},
                ]
            }
        raise AssertionError(f"Unexpected IA URL: {url}")

    concert_tracks = hub._load_lma_card_tracks(lma_cards[0], limit=5, http_get=_hub_ia_http)
    assert len(concert_tracks) == 1
    assert concert_tracks[0].source == "ia_lma"
    assert concert_tracks[0].rid == "https://archive.org/download/jazz1998-07-12.flac16/d1t01_autumn_leaves.flac"
    assert concert_tracks[0].duration_s == 6 * 60 + 45
    resolved_lma = hub.resolve_stream(concert_tracks[0], quality="lossless")
    assert resolved_lma.actual_quality == "lossless"
    assert resolved_lma.codec == "flac"


# ============================================================================
# 4. LRCLIB syncedLyrics <= 5s Duration Match, plainLyrics Fallback & Dual-Insurance
# ============================================================================


def test_lrclib_synced_duration_precision_and_plain_lyrics_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LRCLIB picks <=5s duration-matched syncedLyrics over wrong-length live rows, and falls back to plainLyrics."""
    search_calls: list[str] = []

    def _fake_json_safe(url: str, **_kwargs):
        search_calls.append(url)
        assert url.startswith("https://lrclib.net/api/search?")
        qs = parse_qs(urlsplit(url).query)
        q_str = (qs.get("q") or qs.get("track_name") or [""])[0]
        if "Yellow" in q_str:
            return [
                {
                    "id": 101,
                    "trackName": "Yellow",
                    "artistName": "Coldplay",
                    "albumName": "Live 2012",
                    "duration": 348.0,  # 79s off from 269s studio track!
                    "syncedLyrics": "[00:10.00] Live applause intro\n[00:45.00] Look at the stars (Live)",
                    "plainLyrics": "Live applause intro\nLook at the stars (Live)",
                },
                {
                    "id": 102,
                    "trackName": "Yellow",
                    "artistName": "Coldplay",
                    "albumName": "Parachutes",
                    "duration": 266.8,  # |266.8 - 269.0| = 2.2s <= 5.0s!
                    "syncedLyrics": (
                        "[00:35.56] <00:35.56>Look <00:35.90>at <00:36.20>the <00:36.60>stars\n"
                        "[00:35.56] 仰望满天繁星\n"
                        "[00:38.28] Look how they shine for you"
                    ),
                    "plainLyrics": "Look at the stars\nLook how they shine for you",
                },
                {
                    "id": 103,
                    "trackName": "Yellow",
                    "artistName": "Other Tribute Band",
                    "duration": 269.0,
                    "syncedLyrics": "[00:05.00] Wrong artist cover version",
                },
            ]
        if "无时间轴独立曲" in q_str:
            return [
                {
                    "id": 201,
                    "trackName": "无时间轴独立曲",
                    "artistName": "独立民谣人",
                    "duration": 198.5,  # |198.5 - 200.0| = 1.5s <= 5.0s
                    "syncedLyrics": None,
                    "plainLyrics": "第一行纯文本歌词\n第二行纯文本歌词\n第三行纯文本歌词",
                }
            ]
        return []

    monkeypatch.setattr(lrc_mod, "_fetch_json_safe", _fake_json_safe)
    monkeypatch.setattr(lrc_mod, "_lookup_qq_songmid", lambda *_a, **_kw: "")

    # 4a. Synced lyrics with <= 5s duration match wins over 348s Live row & cleans word tags + bilingual timestamps
    synced_lines = fetch_lyrics_for_track(
        "Yellow",
        "Coldplay",
        duration_s=269,
        album="Parachutes",
        timeout=3.0,
    )
    assert len(synced_lines) == 2
    assert synced_lines[0].time_ms == 35560
    assert synced_lines[0].text == "Look at the stars\n仰望满天繁星"
    assert "<00:" not in synced_lines[0].text
    assert synced_lines[1].text == "Look how they shine for you"

    # 4b. When syncedLyrics is absent, gracefully falls back to plainLyrics as ascending LrcLine items
    clear_lyrics_cache()
    plain_lines = fetch_lyrics_for_track(
        "无时间轴独立曲",
        "独立民谣人",
        duration_s=200,
        timeout=3.0,
    )
    assert len(plain_lines) == 3
    assert [ln.text for ln in plain_lines] == ["第一行纯文本歌词", "第二行纯文本歌词", "第三行纯文本歌词"]
    assert plain_lines[0].time_ms == 0
    assert plain_lines[0].time_ms < plain_lines[1].time_ms < plain_lines[2].time_ms


def test_lrclib_concurrent_dual_insurance_fills_in_when_platform_and_meting_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When NetEase/Meting fail or stall, concurrent LRCLIB dual-insurance seamlessly supplies lyrics."""

    def _slow_empty_primary(src: str, rid: str, deadline: float, **_kw):
        _ = (src, rid, deadline)
        time.sleep(0.18)
        return []

    def _fast_lrclib(title: str, artist: str, deadline: float, **_kw):
        _ = (title, artist, deadline)
        time.sleep(0.12)
        rows = [
            {
                "trackName": "渡口",
                "artistName": "蔡琴",
                "duration": 203.0,
                "syncedLyrics": "[00:12.40] 让我与你握别\n[00:18.10] 再轻轻抽出我的手",
            }
        ]
        return select_best_lrclib_lyrics(rows, title="渡口", artist="蔡琴", duration_s=201.0)

    monkeypatch.setattr(lrc_mod, "_fetch_primary_platform_lrc", _slow_empty_primary)
    monkeypatch.setattr(lrc_mod, "_fetch_lrclib_with_kind", _fast_lrclib)
    monkeypatch.setattr(lrc_mod, "_lookup_qq_songmid", lambda *_a, **_kw: "")

    t0 = time.perf_counter()
    lines = fetch_lyrics_for_track("渡口", "蔡琴", source="wy", rid="211277", duration_s=201, timeout=2.5)
    elapsed = time.perf_counter() - t0
    # Parallel execution takes ~max(0.18, 0.12) ~= 0.19s rather than sequential sum + timeout
    assert elapsed < 0.28, f"Expected concurrent dual-insurance execution (<0.28s), took {elapsed:.3f}s"
    assert len(lines) == 2
    assert lines[0].text == "让我与你握别"


# ============================================================================
# 5. 5+ Multi-Active Federated Search < 1.0s First-Wave Fast Return
# ============================================================================


def test_five_plus_multi_active_federated_search_first_wave_under_1s(tmp_path) -> None:
    """6-source federated search emits first wave and returns ranked enriched tracks in <1.0s despite hung nodes."""

    class _FastSourceProvider:
        def __init__(self, pid: str, delay_s: float, item: CatalogItem):
            self.info = SimpleNamespace(id=pid)
            self._delay_s = delay_s
            self._item = item

        def search(self, query: str, **_kwargs):
            _ = query
            time.sleep(self._delay_s)
            return SimpleNamespace(items=(self._item,))

    class _HungSourceProvider:
        def __init__(self, pid: str):
            self.info = SimpleNamespace(id=pid)

        def search(self, query: str, **_kwargs):
            _ = query
            time.sleep(3.2)  # Would stall 3.2s without first-wave quorum grace clamping!
            return SimpleNamespace(items=())

    class _SixSourceRegistry:
        def providers(self):
            return [
                _FastSourceProvider(
                    "qing_tx",
                    0.05,
                    # Intentionally omit artwork_url/album so Deezer/iTunes metadata lane backfills them!
                    CatalogItem("qing_tx", "0039MnYb0qxYhV", "music", "晴天", creators=("周杰伦",), duration=0),
                ),
                _FastSourceProvider(
                    "qing_wy",
                    0.07,
                    CatalogItem(
                        "qing_wy",
                        "186016",
                        "music",
                        "晴天",
                        creators=("周杰伦",),
                        album="叶惠美",
                        duration=269,
                    ),
                ),
                _FastSourceProvider(
                    "qing_kg",
                    0.08,
                    CatalogItem(
                        "qing_kg",
                        "a" * 32,
                        "music",
                        "七里香",
                        creators=("周杰伦",),
                        album="七里香",
                        duration=299,
                    ),
                ),
                _FastSourceProvider(
                    "deezer_music",
                    0.06,
                    CatalogItem(
                        "deezer_music",
                        "2602481492",
                        "music",
                        "晴天",
                        creators=("周杰伦",),
                        album="叶惠美",
                        duration=269,
                        artwork_url="https://e-cdns-images.dzcdn.net/images/cover/jay/1000x1000.jpg",
                    ),
                ),
                _HungSourceProvider("qing_kw"),
                _HungSourceProvider("live_music_archive"),
            ]

    hub = FreeMusicHub(
        registry=_SixSourceRegistry(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    first_waves: list[tuple[float, list[FreeMusicTrack]]] = []
    t_start = time.perf_counter()

    tracks = hub.search_tracks(
        "周杰伦 晴天",
        source_filter="all",
        limit=20,
        # Leave federated_timeout_s at default (5.5s) to prove first-wave quorum finishes < 1.0s!
        on_first_wave=lambda wave: first_waves.append((time.perf_counter() - t_start, list(wave))),
    )
    total_elapsed = time.perf_counter() - t_start

    assert first_waves, "Expected on_first_wave callback to fire on initial fast provider wave"
    assert first_waves[0][0] < 0.45, f"First wave took {first_waves[0][0]:.3f}s (expected <0.45s)"
    assert total_elapsed < 1.0, f"Full federated search took {total_elapsed:.3f}s (expected <1.0s despite 3.2s stragglers)"
    assert len(tracks) >= 2

    qq_qingtian = next((t for t in tracks if t.source == "qq" and t.title == "晴天"), None)
    assert qq_qingtian is not None
    # Deezer high-res metadata backfilled onto primary QQ track!
    assert qq_qingtian.album == "叶惠美"
    assert qq_qingtian.duration_s == 269
    assert "1000x1000.jpg" in qq_qingtian.cover_url

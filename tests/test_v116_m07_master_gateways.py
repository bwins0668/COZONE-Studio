"""Offline unit tests for v1.1.6 M07 Master/Hi-Res Gateways.

Covers:
1. QingGateway master/Hi-Res levels (jymaster/sky/jyeffect/hires/lossless/exhigh/standard)
   across all 6 sources (wy, qq, kw, kg, mg, bili) and normalized quality metadata preservation.
2. should_trip_gateway_error fast circuit-breaking (<= 2.0s) and per-node consecutive timeout tracking.
3. QingMiguProvider (source='mg') search normalization (ZQ/24-bit -> quality_hint='Hi-Res'),
   24-bit gateway resolution, breaker integration, and backward compatibility of existing 4 lines.
4. Bilibili Hi-Res Lossless FLAC (id == 30251), Dolby (30250), and 320k (30280) DASH extraction,
   public URL SSRF validation, and zero-crash resilience on malformed API JSON.
"""
from __future__ import annotations

import json
import socket
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import bilibili_music_provider as B
from cozone.core import qing_gateway as G
from cozone.core import qing_music_provider as Q
from cozone.core.aggregation_models import CatalogItem, select_best_option
from cozone.core.bilibili_music_provider import (
    BILI_AUDIO_ID_320K,
    BILI_AUDIO_ID_DOLBY,
    BILI_AUDIO_ID_HIRES_FLAC,
    BilibiliMusicProvider,
    detect_bilibili_audio_quality_hint,
    extract_dash_audio_streams,
    is_safe_public_media_url,
)
from cozone.core.media_transport import MediaTransportError, MetadataResponse
from cozone.core.qing_gateway import (
    MASTER_LEVELS,
    SOURCES,
    QingGateway,
    QingGatewayError,
    normalize_gateway_metadata,
    should_trip_gateway_error,
)
from cozone.core.qing_music_provider import (
    HAITANGW_HOST,
    LINE_IDS,
    QING_TIMEOUT_THRESHOLD,
    QingLineProvider,
    QingMiguProvider,
    is_qing_node_tripped,
    migu_quality_hint,
    normalize_migu_song,
    record_qing_node_success,
    record_qing_node_timeout,
    reset_qing_circuit_breakers,
)


@pytest.fixture(autouse=True)
def _offline_guard_and_clean_breakers(monkeypatch: pytest.MonkeyPatch):
    """Forbid all real sockets/DNS and keep circuit breakers isolated per test."""

    def _forbid(*args, **kwargs):
        raise AssertionError(f"M07 offline test attempted real socket/DNS call: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    reset_qing_circuit_breakers()
    yield
    reset_qing_circuit_breakers()


class _MockHTTPResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, amount: int = -1) -> bytes:
        return self._body if amount is None or amount < 0 else self._body[:amount]

    def close(self) -> None:
        return None


class _MockGatewayOpener:
    def __init__(self, responder):
        self.responder = responder
        self.calls: list[tuple[str, dict]] = []

    def open(self, request, timeout=None):
        _ = timeout
        body = json.loads(request.data.decode("utf-8")) if request.data else {}
        self.calls.append((request.full_url, body))
        if request.selector.endswith("/gateway/ticket"):
            return _MockHTTPResponse({"ticket": "tk-m07-test", "expiresAt": int((time.time() + 3600) * 1000)})
        return self.responder(request.full_url, body)


# ============================================================================
# 1. QingGateway: Master Levels Across 6 Sources & Metadata Normalization
# ============================================================================


def test_gateway_resolves_all_master_levels_across_all_six_sources():
    def _respond(_url, body):
        src = body["source"]
        rid = body["rid"]
        lvl = body["level"]
        ext = "flac" if lvl in ("jymaster", "sky", "jyeffect", "hires", "lossless") else "mp3"
        return _MockHTTPResponse({
            "code": 0,
            "data": {
                "url": f"https://cdn.example.test/{src}/{rid}/{lvl}.{ext}",
                "br": 4608000 if lvl == "jymaster" else 320000,
                "size": 120000000 if ext == "flac" else 9600000,
                "type": ext,
                "sr": 192000 if lvl == "jymaster" else 44100,
                "bit_depth": 24 if lvl in ("jymaster", "sky", "hires") else 16,
            },
        })

    opener = _MockGatewayOpener(_respond)
    gw = QingGateway(opener=opener)

    assert SOURCES == ("wy", "qq", "kw", "kg", "mg", "bili")
    assert MASTER_LEVELS == ("jymaster", "sky", "jyeffect", "hires", "lossless", "exhigh", "standard")

    sample_rids = {
        "wy": "186016",
        "qq": "0039MnYb0qxYhV",
        "kw": "123456",
        "kg": "a" * 32,
        "mg": "60054701923",
        "bili": "BV1Mq4y1U7Lw",
    }
    for src in SOURCES:
        for lvl in MASTER_LEVELS:
            res = gw.resolve(src, sample_rids[src], lvl)
            assert res["url"].startswith(f"https://cdn.example.test/{src}/{sample_rids[src]}/{lvl}.")
            assert res["resolved_level"] == lvl
            assert res["encode_type"] in ("flac", "mp3")

    with pytest.raises(QingGatewayError):
        gw.resolve("unknown_src", "123", "jymaster")
    with pytest.raises(QingGatewayError):
        gw.resolve("wy", "123", "invalid_tier")
    with pytest.raises(QingGatewayError):
        gw.resolve("mg", "非ASCII标识", "hires")


def test_gateway_preserves_legacy_keys_and_normalizes_master_metadata():
    def _respond(_url, _body):
        return _MockHTTPResponse({
            "code": 0,
            "data": {
                "url": "https://cdn.example.test/master_24_192.flac?sig=abc",
                "br": 4608000,
                "size": 186980254,
                "type": "FLAC",
                "sr": 192000,
                "bit_depth": 24,
                "extra_vendor_tag": "keep-me",
            },
        })

    gw = QingGateway(opener=_MockGatewayOpener(_respond))
    data = gw.resolve("wy", "186016", "jymaster")

    # Legacy keys preserved intact
    assert data["url"] == "https://cdn.example.test/master_24_192.flac?sig=abc"
    assert data["br"] == 4608000
    assert data["size"] == 186980254
    assert data["type"] == "FLAC"
    assert data["sr"] == 192000
    assert data["extra_vendor_tag"] == "keep-me"

    # Normalized quality metadata keys added cleanly
    assert data["sample_rate"] == 192000
    assert data["bit_depth"] == 24
    assert data["bitrate_kbps"] == 4608
    assert data["encode_type"] == "flac"
    assert data["size_bytes"] == 186980254
    assert data["resolved_level"] == "jymaster"


def test_gateway_metadata_normalization_handles_strings_units_and_cache_copy_isolation():
    raw = {
        "url": "https://cdn.example.test/track.flac",
        "sr": "96kHz",
        "bitDepth": "24bit",
        "br": "1411kbps",
        "size": "52.83MB",
        "type": "audio/flac",
        "level": "HiRes",
    }
    norm = normalize_gateway_metadata(raw, "jymaster")
    assert norm["sample_rate"] == 96000
    assert norm["bit_depth"] == 24
    assert norm["bitrate_kbps"] == 1411
    assert norm["encode_type"] == "flac"
    assert norm["size_bytes"] == int(round(52.83 * 1024 * 1024))
    assert norm["resolved_level"] == "hires"

    # Cache returns defensive copy so caller mutation cannot poison cached metadata
    opener = _MockGatewayOpener(lambda _u, _b: _MockHTTPResponse({"code": 0, "data": dict(raw)}))
    gw = QingGateway(opener=opener)
    first = gw.resolve("mg", "60054701923", "hires")
    first["sample_rate"] = 8000
    first["url"] = "https://mutated.invalid/x.mp3"
    second = gw.resolve("mg", "60054701923", "hires")
    assert second["sample_rate"] == 96000
    assert second["url"] == "https://cdn.example.test/track.flac"
    assert sum(1 for u, _ in opener.calls if u.endswith("/music/resolve-url")) == 1


# ============================================================================
# 2. Fast Timeout Circuit-Breaker & Per-Node Consecutive Timeout Tracking
# ============================================================================


@pytest.mark.parametrize("msg", [
    "网关请求超时",
    "socket timed out",
    "Read operation TIMEOUT",
    "青听音乐网关访问券已失效",
    "青听音乐网关未发放访问券",
    "青听音乐网关暂时不可用",
    "无法连接青听音乐网关（URLError）",
    "403",
    "HTTP 403 Forbidden",
    "502 Bad Gateway",
    "HTTP/1.1 503 Service Unavailable",
    "504 Gateway Time-out",
])
def test_should_trip_gateway_error_matches_all_outage_and_timeout_tokens(msg: str):
    assert should_trip_gateway_error(msg) is True
    # Re-exported identically from qing_music_provider
    assert Q.should_trip_gateway_error is G.should_trip_gateway_error
    assert Q.should_trip_gateway_error(msg) is True


@pytest.mark.parametrize("msg", [
    "",
    None,
    "该曲目在青听音乐网关没有可用完整文件",
    "歌曲标识无效",
    "音质档位无效",
    "网关请求已取消",
    "song rid 14032 not found",
    "rid 55021 missing",
])
def test_should_trip_gateway_error_ignores_non_outage_messages(msg):
    assert should_trip_gateway_error(msg) is False


def test_unreachable_gateway_timeout_trips_haitangw_under_2s_without_cascade():
    open_calls = 0

    class _TimingOutOpener:
        def open(self, request, timeout=None):
            nonlocal open_calls
            _ = (request, timeout)
            open_calls += 1
            time.sleep(0.03)
            raise TimeoutError("The read operation timed out")

    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if parsed.hostname == HAITANGW_HOST:
            return MetadataResponse(url, json.dumps({"data": {"qualities": []}}).encode(), "application/json")
        if parsed.hostname == "music-api.gdstudio.xyz":
            br = qs["br"][0]
            if br == "999":
                return MetadataResponse(
                    url,
                    json.dumps({"url": "https://m801.music.126.net/fast_fallback.flac", "br": 1411, "size": 41000000}).encode(),
                    "application/json",
                )
            return MetadataResponse(url, b"{}", "application/json")
        raise AssertionError(f"Unexpected URL: {url}")

    gw = QingGateway(opener=_TimingOutOpener())
    provider = QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源", fetch=_fetch, gateway=gw)
    item = CatalogItem("qing_wy", "186016", "music", "晴天", creators=("周杰伦",), duration=269)

    t0 = time.perf_counter()
    opts1 = provider.detail(item)
    elapsed1 = time.perf_counter() - t0

    assert elapsed1 <= 2.0, f"Unreachable gateway should trip fast (<= 2.0s), took {elapsed1:.3f}s"
    assert is_qing_node_tripped(HAITANGW_HOST) is True
    assert open_calls <= 2  # At most 1 attempt per base, never 44s multi-tier cascade
    assert len(opts1) == 1 and opts1[0].format == "FLAC"

    # Second request skips gateway immediately (< 10ms) with 0 new gateway calls
    before_calls = open_calls
    t1 = time.perf_counter()
    opts2 = provider.detail(item)
    elapsed2 = time.perf_counter() - t1
    assert open_calls == before_calls
    assert elapsed2 < 0.05
    assert len(opts2) == 1 and opts2[0].format == "FLAC"


def test_gateway_503_across_all_bases_stops_after_single_pass_and_marks_trippable():
    resolve_attempts = 0

    def _respond(_url, _body):
        nonlocal resolve_attempts
        resolve_attempts += 1
        raise HTTPError(_url, 503, "Service Unavailable", {}, None)

    gw = QingGateway(opener=_MockGatewayOpener(_respond))
    with pytest.raises(QingGatewayError) as exc_info:
        gw.resolve("wy", "186016", "jymaster", timeout=5.0)

    assert resolve_attempts == len(G.BASES)
    assert should_trip_gateway_error(str(exc_info.value)) is True
    assert "503" in str(exc_info.value)


def test_record_qing_node_timeout_consecutive_threshold_and_reset():
    host = "api.qijieya.cn"
    assert QING_TIMEOUT_THRESHOLD == 2
    assert is_qing_node_tripped(host) is False

    # 1st timeout does not trip default threshold (2)
    assert record_qing_node_timeout(host) is False
    assert is_qing_node_tripped(host) is False

    # Healthy response resets consecutive timeout counter
    record_qing_node_success(host)
    assert record_qing_node_timeout(host) is False
    assert is_qing_node_tripped(host) is False

    # 2nd consecutive timeout trips circuit breaker cleanly
    assert record_qing_node_timeout("https://api.qijieya.cn/meting/?server=netease") is True
    assert is_qing_node_tripped(host) is True

    # Reset clears both cooldowns and timeout counters
    reset_qing_circuit_breakers()
    assert is_qing_node_tripped(host) is False
    assert record_qing_node_timeout(host) is False

    # Explicit threshold=1 trips immediately
    assert record_qing_node_timeout(HAITANGW_HOST, threshold=1, cooldown_s=60.0) is True
    assert is_qing_node_tripped(HAITANGW_HOST) is True


def test_qing_line_provider_document_timeout_trips_only_failing_node():
    def _fetch(url: str, **_kwargs):
        host = urlsplit(url).hostname
        if host == "api.qijieya.cn":
            raise MediaTransportError("媒体请求超过总时限")
        if host == "api.i-meto.com":
            body = [{"title": "渡口", "author": "蔡琴", "url": "https://m801.music.126.net/ok.flac"}]
            return MetadataResponse(url, json.dumps(body).encode(), "application/json")
        if host == "music-api.gdstudio.xyz":
            return MetadataResponse(url, b"{}", "application/json")
        raise AssertionError(f"Unexpected URL: {url}")

    provider = QingLineProvider(
        source_id="wy",
        provider_id="qing_wy",
        name="小云源",
        fetch=_fetch,
        gateway=None,
        meting_fallback=True,
    )
    item = CatalogItem("qing_wy", "211277", "music", "渡口", creators=("蔡琴",))

    # Two consecutive timeouts on api.qijieya.cn trip it while api.i-meto.com stays healthy
    opts1 = provider.detail(item)
    assert len(opts1) == 1 and opts1[0].format == "FLAC"
    assert is_qing_node_tripped("api.qijieya.cn") is False
    assert is_qing_node_tripped("api.i-meto.com") is False

    opts2 = provider.detail(item)
    assert len(opts2) == 1 and opts2[0].format == "FLAC"
    assert is_qing_node_tripped("api.qijieya.cn") is True
    assert is_qing_node_tripped("api.i-meto.com") is False


# ============================================================================
# 3. QingMiguProvider (source='mg') 24-bit ZQ/Hi-Res Normalization & Detail
# ============================================================================


def test_qing_migu_provider_search_normalizes_zq_24bit_to_hires_quality_hint():
    migu_payload = {
        "songResultData": {
            "result": [
                {
                    "copyrightId": "60054701923",
                    "name": "晴天",
                    "singers": [{"id": "112", "name": "周杰伦"}],
                    "albums": [{"id": "88", "name": "叶惠美"}],
                    "duration": 269,
                    "imgItems": [
                        {"imgSizeType": "01", "img": "http://d.musicapp.migu.cn/prod/small.jpg"},
                        {"imgSizeType": "03", "img": "http://d.musicapp.migu.cn/prod/large.jpg"},
                    ],
                    "newRateFormats": [
                        {"formatType": "PQ", "fileType": "mp3"},
                        {"formatType": "SQ", "fileType": "flac"},
                        {"formatType": "ZQ", "androidNewFormatType": "ZQ24", "bitDepth": 24, "sampleRate": 96000},
                    ],
                },
                {
                    "copyrightId": "60054701924",
                    "name": "七里香",
                    "singers": [{"name": "周杰伦"}],
                    "albums": [{"name": "七里香"}],
                    "duration": "04:59",
                    "rateFormats": [{"formatType": "SQ", "fileType": "flac"}],
                },
                {
                    "copyrightId": "60054701925",
                    "name": "夜曲",
                    "singers": [{"name": "周杰伦"}],
                    "rateFormats": [{"formatType": "HQ", "fileType": "mp3"}],
                },
                {
                    "copyrightId": "60054701926",
                    "name": "Chrono Theme",
                    "singers": [{"name": "Composer"}],
                    "rateFormats": [{"formatType": "PQ", "desc": "through standard stream"}],
                },
            ]
        }
    }

    def _fetch(url: str, **_kwargs):
        assert urlsplit(url).hostname == "pd.musicapp.migu.cn"
        return MetadataResponse(url, json.dumps(migu_payload).encode("utf-8"), "application/json")

    provider = QingMiguProvider(fetch=_fetch)
    assert provider.source_id == "mg"
    assert provider.info.id == "qing_mg"

    rows = provider.search_rows("周杰伦", limit=10)
    assert [r["source"] for r in rows] == ["mg", "mg", "mg", "mg"]
    assert [r["quality_hint"] for r in rows] == ["Hi-Res", "FLAC", "320k", "128k"]
    assert rows[0]["is_hires_24bit"] is True
    assert rows[0]["cover_url"] == "https://d.musicapp.migu.cn/prod/large.jpg"
    assert rows[1]["duration"] == 299.0

    page = provider.search("周杰伦", limit=10)
    assert len(page.items) == 4
    first = page.items[0]
    assert first.item_id == "60054701923"
    assert first.formats[0] == "Hi-Res"
    assert "migu:zq_24bit" in first.evidence
    assert "migu:quality_hint:Hi-Res" in first.evidence
    assert "migu:quality_hint:FLAC" in page.items[1].evidence
    assert "migu:quality_hint:320k" in page.items[2].evidence
    assert "migu:quality_hint:128k" in page.items[3].evidence


def test_qing_migu_normalization_handles_legacy_shape_ssrf_covers_and_malformed_rows():
    assert migu_quality_hint({"has24Bit": True}) == "Hi-Res"
    assert migu_quality_hint({"resourceType": "E"}) == "Hi-Res"
    assert migu_quality_hint({"bitDepth": 24}) == "Hi-Res"
    assert migu_quality_hint(None) == "128k"

    assert normalize_migu_song(None) is None
    assert normalize_migu_song({"copyrightId": "../escape", "name": "Bad"}) is None
    assert normalize_migu_song({"copyrightId": "60054701923", "name": ""}) is None

    row = normalize_migu_song({
        "id": "69910406784",
        "songName": "渡口",
        "singerName": "蔡琴",
        "albumName": "民歌蔡琴",
        "dt": 203000,
        "has24Bit": True,
        "cover": "http://127.0.0.1:8080/private.jpg",
    })
    assert row is not None
    assert row["source"] == "mg"
    assert row["rid"] == "69910406784"
    assert row["quality_hint"] == "Hi-Res"
    assert row["duration"] == 203.0
    assert row["cover_url"] == ""  # SSRF private cover stripped safely


def test_qing_migu_provider_detail_resolves_24bit_master_via_gateway_and_preserves_specs():
    gw_calls: list[tuple[str, str, str]] = []

    class _MockMiguGateway:
        def resolve(self, source, rid, level, *, cancel=None, timeout=10):
            _ = (cancel, timeout)
            gw_calls.append((source, rid, level))
            if level == "jymaster":
                return normalize_gateway_metadata({
                    "url": "https://freetyst.nf.migu.cn/master_24_192.flac",
                    "br": 4608000,
                    "size": 148000000,
                    "type": "flac",
                    "sr": 192000,
                    "bit_depth": 24,
                }, level)
            if level == "lossless":
                return normalize_gateway_metadata({
                    "url": "https://freetyst.nf.migu.cn/cd_16_44.flac",
                    "br": 1411000,
                    "size": 42000000,
                    "type": "flac",
                    "sr": 44100,
                    "bit_depth": 16,
                }, level)
            raise QingGatewayError("该曲目在青听音乐网关没有可用完整文件")

    provider = QingMiguProvider(fetch=lambda *_a, **_k: None, gateway=_MockMiguGateway())
    item = CatalogItem(
        "qing_mg",
        "60054701923",
        "music",
        "晴天",
        creators=("周杰伦",),
        duration=269,
        source_url="https://music.migu.cn/v3/music/song/60054701923",
        formats=("Hi-Res", "FLAC", "MP3"),
        evidence=("migu:catalog", "migu:source:mg", "migu:quality_hint:Hi-Res", "migu:zq_24bit"),
    )

    options = provider.detail(item)
    assert len(options) == 2
    assert all(call[0] == "mg" for call in gw_calls)
    assert gw_calls[0] == ("mg", "60054701923", "jymaster")

    best = select_best_option(options)
    assert best is not None
    assert best.url == "https://freetyst.nf.migu.cn/master_24_192.flac"
    assert best.quality.bit_depth == 24
    assert best.quality.sample_rate == 192000
    assert best.quality.lossless is True
    assert "Hi-Res" in best.quality.label
    assert "migu:quality_hint:Hi-Res" in best.evidence


def test_qing_migu_provider_gateway_timeout_trips_breaker_and_falls_back_to_gdstudio():
    gd_calls: list[str] = []

    class _TimeoutGateway:
        def __init__(self):
            self.calls = 0

        def resolve(self, *_a, **_kw):
            self.calls += 1
            raise QingGatewayError("网关请求超时")

    def _fetch(url: str, **_kwargs):
        gd_calls.append(url)
        qs = parse_qs(urlsplit(url).query)
        assert qs.get("source") == ["migu"]
        br = qs["br"][0]
        if br == "999":
            # First tier returns an SSRF loopback URL -> must be rejected!
            return MetadataResponse(
                url,
                json.dumps({"url": "https://127.0.0.1/poison.flac", "br": 999, "size": 50000000}).encode(),
                "application/json",
            )
        if br == "740":
            return MetadataResponse(
                url,
                json.dumps({"url": "https://cdn.migu.example/safe_lossless.flac", "br": 980, "size": 39000000}).encode(),
                "application/json",
            )
        return MetadataResponse(url, b"{}", "application/json")

    gw = _TimeoutGateway()
    provider = QingMiguProvider(fetch=_fetch, gateway=gw)
    item = CatalogItem(
        "qing_mg",
        "60054701923",
        "music",
        "晴天",
        creators=("周杰伦",),
        source_url="https://music.migu.cn/v3/music/song/60054701923",
        formats=("Hi-Res", "FLAC"),
        evidence=("migu:zq_24bit",),
    )

    options = provider.detail(item)
    assert gw.calls == 1  # Tripped on first timeout, did not stall remaining tiers
    assert is_qing_node_tripped(HAITANGW_HOST) is True
    assert len(options) == 1
    assert options[0].url == "https://cdn.migu.example/safe_lossless.flac"
    assert options[0].format == "FLAC"
    assert options[0].quality.lossless is True


def test_existing_qing_four_lines_remain_strictly_backward_compatible():
    assert LINE_IDS == ("kg", "tx", "wy", "kw")
    with pytest.raises(Q.MusicProviderError):
        QingLineProvider(source_id="mg", provider_id="qing_mg", name="legacy-reject")


# ============================================================================
# 4. Bilibili Hi-Res FLAC (30251), Dolby (30250), 320k (30280), SSRF & Malformed JSON
# ============================================================================


def _bili_provider_with_playurl(playurl_data: dict, *, probe=None):
    bvid = "BV1Mq4y1U7Lw"
    paths = {
        "search": "/x/web-interface/search/type",
        "view": "/x/web-interface/view",
        "playurl": "/x/player/playurl",
    }
    responses = {
        "search": {"result": [{"bvid": bvid, "title": "高解析音乐测试", "author": "测试UP", "duration": "3:20"}], "numPages": 1},
        "view": {"bvid": bvid, "state": 0, "rights": {"download": 1}, "pages": [{"cid": 42, "part": "主音轨", "duration": 200}]},
        "playurl": playurl_data,
    }

    def _fetch(endpoint, params, **kwargs):
        _ = (params, kwargs)
        return SimpleNamespace(
            url="https://api.bilibili.com" + paths[endpoint],
            status=200,
            body=json.dumps({"code": 0, "data": responses[endpoint]}).encode("utf-8"),
            body_truncated=False,
        )

    item = CatalogItem(
        "bilibili_music",
        bvid,
        "music",
        "高解析音乐测试",
        creators=("测试UP",),
        source_url="https://www.bilibili.com/video/" + bvid,
    )
    return BilibiliMusicProvider(fetch=_fetch, probe=probe), item


def test_bilibili_extract_dash_hires_30251_flac_dolby_30250_and_320k_30280():
    playurl = {
        "timelength": 200000,
        "dash": {
            "audio": [
                {
                    "id": BILI_AUDIO_ID_320K,
                    "codecs": "mp4a.40.2",
                    "bandwidth": 319335,
                    "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/aac320.m4s",
                },
                {
                    "id": 30232,
                    "codecs": "mp4a.40.2",
                    "bandwidth": 132000,
                    "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/aac132.m4s",
                },
            ],
            "dolby": {
                "type": 2,
                "audio": [
                    {
                        "id": BILI_AUDIO_ID_DOLBY,
                        "codecs": "ec-3",
                        "bandwidth": 512000,
                        "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/dolby.m4s",
                    }
                ],
            },
            "flac": {
                "display": True,
                "audio": {
                    "id": BILI_AUDIO_ID_HIRES_FLAC,
                    "codecs": "fLaC",
                    "bandwidth": 1680000,
                    "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/hires.flac",
                    "backupUrl": ["https://upos-sz-mirrorhw.bilivideo.com/hires.flac"],
                },
            },
        },
    }

    streams = extract_dash_audio_streams(playurl)
    assert [s["id"] for s in streams] == [30251, 30250, 30280, 30232]
    assert [s["quality_hint"] for s in streams] == ["Hi-Res FLAC", "Dolby", "320k", "132k"]
    assert streams[0]["lossless"] is True and streams[0]["codec"] == "flac" and streams[0]["format"] == "flac"
    assert streams[1]["lossless"] is False and streams[1]["codec"] == "eac3"
    assert streams[2]["lossless"] is False and streams[2]["codec"] == "aac"
    assert detect_bilibili_audio_quality_hint(playurl) == "Hi-Res FLAC"

    # Without flac, highest hint is Dolby; without dolby, highest hint is 320k
    del playurl["dash"]["flac"]
    assert detect_bilibili_audio_quality_hint(playurl) == "Dolby"
    del playurl["dash"]["dolby"]
    assert detect_bilibili_audio_quality_hint(playurl) == "320k"


def test_bilibili_detail_exposes_30251_flac_raw_and_mp4_wrapped_plus_dolby_and_320k():
    playurl = {
        "timelength": 200000,
        "dash": {
            "audio": [
                {"id": 30280, "codecs": "mp4a.40.2", "bandwidth": 319335, "baseUrl": "https://cdn.example/320k.m4a"},
            ],
            "dolby": {
                "type": 2,
                "audio": [
                    {"id": 30250, "codecs": "ec-3", "bandwidth": 512000, "baseUrl": "https://cdn.example/dolby.m4s"},
                ],
            },
            "flac": {
                "display": True,
                "audio": {
                    "id": 30251,
                    "codecs": "fLaC",
                    "bandwidth": 1720000,
                    "baseUrl": "https://cdn.example/hires.flac",
                },
            },
        },
    }

    # Case A: raw fLaC stream prefix
    def _probe_raw_flac(url, **_kwargs):
        if "hires.flac" in url:
            return SimpleNamespace(status=200, prefix=b"fLaC\x00\x00\x00\x22" + b"\x00" * 16, total_bytes=48000000)
        return SimpleNamespace(status=200, prefix=b"\x00\x00\x00\x18ftypisom", total_bytes=8000000)

    provider_a, item_a = _bili_provider_with_playurl(playurl, probe=_probe_raw_flac)
    opts_a = provider_a.detail(item_a)
    assert [o.option_id for o in opts_a] == ["cid42-audio-30251", "cid42-audio-30250", "cid42-audio-30280"]

    flac_opt, dolby_opt, aac_opt = opts_a
    assert flac_opt.downloadable is True
    assert flac_opt.format == "flac" and flac_opt.mime == "audio/flac"
    assert flac_opt.quality.codec == "flac" and flac_opt.quality.lossless is True
    assert "Hi-Res" in flac_opt.quality.label
    assert "bilibili:quality-hint:Hi-Res FLAC" in flac_opt.evidence

    assert dolby_opt.downloadable is True
    assert dolby_opt.quality.codec == "eac3" and dolby_opt.quality.lossless is False
    assert "bilibili:quality-hint:Dolby" in dolby_opt.evidence

    assert aac_opt.downloadable is True
    assert aac_opt.quality.codec == "aac" and aac_opt.quality.lossless is False
    assert "bilibili:quality-hint:320k" in aac_opt.evidence

    best = select_best_option(opts_a)
    assert best is not None and best.option_id == "cid42-audio-30251"

    # Case B: MP4/M4S-wrapped FLAC DASH segment (ftyp prefix)
    def _probe_mp4_flac(_url, **_kwargs):
        return SimpleNamespace(status=200, prefix=b"\x00\x00\x00\x18ftypiso5", total_bytes=46000000)

    provider_b, item_b = _bili_provider_with_playurl(playurl, probe=_probe_mp4_flac)
    opts_b = provider_b.detail(item_b)
    assert opts_b[0].option_id == "cid42-audio-30251"
    assert opts_b[0].downloadable is True
    assert opts_b[0].format == "flac" and opts_b[0].mime == "audio/mp4"
    assert opts_b[0].quality.codec == "flac" and opts_b[0].quality.lossless is True


def test_bilibili_ssrf_guard_blocks_non_public_and_non_https_urls():
    unsafe_urls = (
        "http://upos-sz-mirrorcos.bilivideo.com/hires.flac",
        "https://127.0.0.1/hires.flac",
        "https://localhost/hires.flac",
        "https://sub.localhost/hires.flac",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/internal.flac",
        "https://172.16.0.1/internal.flac",
        "https://192.168.1.1/router.flac",
        "https://100.64.0.1/cgnat.flac",
        "https://224.0.0.1/multicast.flac",
        "https://[::1]/loopback.flac",
        "https://[::ffff:127.0.0.1]/mapped.flac",
        "https://nas.local/hires.flac",
        "https://metadata.internal/hires.flac",
        "https://home.home.arpa/hires.flac",
        "https://user:pass@upos-sz-mirrorcos.bilivideo.com/hires.flac",
    )
    for bad in unsafe_urls:
        assert is_safe_public_media_url(bad) is False, f"Expected SSRF rejection for {bad}"

    assert is_safe_public_media_url("https://upos-sz-mirrorcos.bilivideo.com/hires.flac") is True

    # detail() never probes SSRF baseUrl and fails over cleanly to safe public backupUrl
    probed_urls: list[str] = []

    def _probe(url, **_kwargs):
        probed_urls.append(url)
        return SimpleNamespace(status=200, prefix=b"fLaC\x00\x00\x00\x22", total_bytes=32000000)

    playurl = {
        "timelength": 200000,
        "dash": {
            "flac": {
                "display": True,
                "audio": {
                    "id": 30251,
                    "codecs": "fLaC",
                    "bandwidth": 1500000,
                    "baseUrl": "https://127.0.0.1/evil.flac",
                    "backupUrl": [
                        "https://169.254.169.254/meta.flac",
                        "https://upos-sz-mirrorhw.bilivideo.com/safe_hires.flac",
                    ],
                },
            },
            "audio": [],
        },
    }
    provider, item = _bili_provider_with_playurl(playurl, probe=_probe)
    (opt,) = provider.detail(item)
    assert probed_urls == ["https://upos-sz-mirrorhw.bilivideo.com/safe_hires.flac"]
    assert opt.downloadable is True
    assert opt.url == "https://upos-sz-mirrorhw.bilivideo.com/safe_hires.flac"
    assert opt.option_id == "cid42-audio-30251"


@pytest.mark.parametrize("malformed", [
    None,
    [],
    "broken",
    12345,
    {"dash": None},
    {"dash": "not-a-dict"},
    {"dash": {"flac": "bad", "dolby": 123, "audio": "not-a-list"}},
    {"dash": {"flac": {"audio": "not-a-dict"}, "dolby": {"audio": [None, 42]}, "audio": [None, {"id": True}]}},
    {"dash": {"flac": {"audio": {"id": 30251, "codecs": 999, "baseUrl": "https://cdn.example/a.flac"}}}},
    {"dash": {"flac": {"audio": {"id": 30251, "drm_tech_type": 1, "baseUrl": "https://cdn.example/drm.flac"}}}},
])
def test_bilibili_malformed_dash_json_never_crashes(malformed):
    assert extract_dash_audio_streams(malformed) == []
    assert detect_bilibili_audio_quality_hint(malformed) == ""

    if isinstance(malformed, dict):
        playurl = {"timelength": 200000, **malformed}
        provider, item = _bili_provider_with_playurl(
            playurl,
            probe=lambda *_a, **_k: pytest.fail("malformed/DRM payload must not probe"),
        )
        opts = provider.detail(item)
        assert len(opts) == 1
        assert opts[0].downloadable is False


def test_bilibili_detail_succeeds_when_only_dash_flac_present_without_audio_list():
    playurl = {
        "timelength": 200000,
        "dash": {
            "audio": None,
            "flac": {
                "display": True,
                "audio": {
                    "id": 30251,
                    "codecs": "fLaC",
                    "bandwidth": 1800000,
                    "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/only_flac.flac",
                },
            },
        },
    }
    provider, item = _bili_provider_with_playurl(
        playurl,
        probe=lambda *_a, **_k: SimpleNamespace(status=200, prefix=b"fLaC\x00\x00\x00\x22", total_bytes=51000000),
    )
    (opt,) = provider.detail(item)
    assert opt.downloadable is True
    assert opt.option_id == "cid42-audio-30251"
    assert opt.format == "flac"
    assert opt.quality.lossless is True
